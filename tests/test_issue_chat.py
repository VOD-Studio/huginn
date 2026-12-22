"""Direct issue drafting in private and group chats (natural language tool and /issue command)."""

import asyncio
import base64
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from PIL import Image
from telegram.error import BadRequest

from huginn.github import GitHub, GitHubError, GitHubIssue, IssueConflict
from huginn.spec import Range

OWNER = 42
GUEST = 8_000_000_001
GUEST2 = 8_000_000_002
ADMIN2 = 8_000_000_003
STRANGER = 123
EXTRA = pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
SECOND_ADMIN = pytest.mark.parametrize("chat", [GUEST], indirect=True)
TEAM = pytest.mark.parametrize(
    "chat",
    [{"chat_users": f"{GUEST},{GUEST2}", "admins": str(ADMIN2)}],
    indirect=True,
)
FORWARD = {"type": "user", "date": 100, "sender_user": {"id": 3, "is_bot": False, "first_name": "User"}}


def photo(file_id="img1"):
    return [{"file_id": file_id, "file_unique_id": f"u-{file_id}", "width": 800, "height": 600}]


def make_image(color="navy", fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (600, 400), color).save(buf, fmt)
    return buf.getvalue()


def issue_tool_response(title="[ui] 设计新 App 图标", body="### 需求\n设计新图标并调研应用内切换", labels=None, **review):
    args = json.dumps({"title": title, "body": body, "labels": ["enhancement"] if labels is None else labels,
                       "missing": [], "risks": [], **review})
    call = SimpleNamespace(type="function_call", name="draft_issue", arguments=args)
    return SimpleNamespace(status="completed", output=[call], output_text="已在 GitHub 创建 #999")


def issue_json_response(title="[ui] 设计新 App 图标", body="### 需求\n设计新图标", labels=None, **review):
    payload = {"title": title, "body": body, "labels": ["enhancement"] if labels is None else labels,
               "missing": [], "risks": [], **review}
    return SimpleNamespace(status="completed", output_text=json.dumps(payload))


def publishing_github(number):
    return SimpleNamespace(
        search_issues=AsyncMock(return_value=([], False)),
        create_issue=AsyncMock(return_value=f"https://github.com/VOD-Studio/ArkClash/issues/{number}"),
    )


def test_natural_language_draft_issue_creates_confirmable_draft_and_submits(chat):
    async def run():
        gh = publishing_github(42)
        chat.bot.github = gh
        async with chat.app:
            chat.create.return_value = issue_tool_response(
                title="[ui] 设计新图标 8.8.8.8",
                body="### 需求\n调研图标切换，排除 1.1.1.1",
                labels=["enhancement", "unknown-label", "enhancement"],
            )
            await chat.send("创建一个issue,设计一组新的app图标，然后研究看看应用内支持更换")

            params = chat.create.await_args.kwargs
            assert params["parallel_tool_calls"] is False
            assert [t["name"] for t in params["tools"]] == ["bot_profile", "draft_issue", "search_resolved_issues"]
            assert "draft_issue" in params["instructions"]

            # Model's fake output_text must never be sent; a confirmable draft card is sent instead.
            draft_msg = chat.messages[-1]
            assert "已在 GitHub 创建" not in draft_msg["text"]
            assert "草稿 #1" in draft_msg["text"]
            assert "[ui] 设计新图标 [IP]" in draft_msg["text"]
            assert "1.1.1.1" not in draft_msg["text"]
            assert "unknown-label" not in draft_msg["text"]
            assert not gh.create_issue.await_count

            draft = chat.bot.store.get_draft(1)
            assert draft is not None
            assert draft.title == "[ui] 设计新图标 [IP]"
            assert draft.labels == ["enhancement"]
            assert draft.status == "pending"

            # Conversation history notes that the draft is awaiting confirmation, not yet created.
            chat.create.return_value = SimpleNamespace(status="completed", output_text="还没有提交，等你确认。")
            await chat.send("建好了吗？")
            history = chat.create.await_args.kwargs["input"]
            assert "尚未提交到 GitHub" in history[1]["content"]

            # Clicking confirm creates the GitHub issue once; duplicate clicks are ignored.
            await chat.click(draft_msg, column=0)
            await chat.click(draft_msg, column=0)
            gh.create_issue.assert_awaited_once_with(draft.title, draft.body, ["enhancement"])
            assert chat.bot.store.get_draft(1).status == "created"
            assert "issues/42" in chat.calls["editMessageText"][-1].parameters["text"]

    asyncio.run(run())


def test_natural_language_draft_with_context_and_photo_supports_revision(chat):
    async def run():
        chat.results["icon1.jpg"] = make_image("teal")
        async with chat.app:
            chat.create.return_value = SimpleNamespace(status="completed", output_text="可以考虑两套图标风格。")
            await chat.send("想给 ArkClash 换一套新图标")

            chat.create.return_value = issue_tool_response(
                title="[ui] 适配新图标风格",
                body="### 需求\n参考截图重新设计图标",
                labels=["enhancement"],
            )
            await chat.send(None, photo=photo("icon1"), caption="创建一个 issue，按这个风格来")

            draft = chat.bot.store.get_draft(1)
            assert draft is not None and draft.tg_message_id
            material = chat.bot.store.job_material(draft.job_id)
            assert "维护者私聊直接创建" in material
            assert "想给 ArkClash 换一套新图标" in material
            assert chat.bot.store.job_images(draft.job_id) == [(1, "icon1")]

            # Replying to the draft card revises it with both the saved context and original photo.
            chat.create.return_value = issue_json_response(
                title="[ui] 适配新图标风格（含深色模式）",
                body="### 需求\n参考截图重新设计并适配深色模式",
                labels=["enhancement", "needs-device"],
            )
            await chat.send("加上深色模式适配", reply=draft.tg_message_id)
            revise_parts = chat.create.await_args.kwargs["input"][0]["content"]
            assert any("维护者私聊直接创建" in p.get("text", "") for p in revise_parts)
            assert any("加上深色模式适配" in p.get("text", "") for p in revise_parts)
            assert any(p["type"] == "input_image" for p in revise_parts)
            updated = chat.bot.store.get_draft(1)
            assert updated.title == "[ui] 适配新图标风格（含深色模式）"
            assert updated.labels == ["enhancement", "needs-device"]

    asyncio.run(run())


def test_publish_quoted_image_after_confirmation_and_retry(chat, monkeypatch):
    async def run():
        gh = GitHub("test", "org/repo")
        chat.bot.github = gh
        chat.results["quoted.jpg"] = make_image()
        reply = {
            "message_id": 77, "date": 150, "chat": {"id": OWNER, "type": "private"},
            "photo": photo("quoted"),
        }
        requests = []
        uploaded = None
        issues = []

        async def request(req, **kwargs):
            nonlocal uploaded
            requests.append(req)
            path = req.url.path
            if path == "/search/issues":
                return httpx.Response(200, json={"items": [], "total_count": 0}, request=req)
            if "/git/ref/" in path:
                return httpx.Response(200 if uploaded else 404, request=req)
            if path.endswith("/commits/HEAD"):
                return httpx.Response(200, text="a" * 40, request=req)
            data = json.loads(req.content) if req.content else {}
            if path.endswith("/git/refs"):
                assert data == {"ref": "refs/heads/huginn-issue-images", "sha": "a" * 40}
                return httpx.Response(201, request=req)
            if "/contents/screenshots/" in path:
                info = {"type": "file", "html_url": "https://github.com/org/repo/blob/huginn-issue-images/img.jpg"}
                if req.method == "GET":
                    assert path == uploaded and req.url.params["ref"] == "huginn-issue-images"
                    return httpx.Response(200, json=info, request=req)
                assert data["branch"] == "huginn-issue-images"
                with Image.open(io.BytesIO(base64.b64decode(data["content"]))) as img:
                    assert img.format == "JPEG" and img.size == (600, 400)
                if uploaded:
                    return httpx.Response(422, request=req)
                uploaded = path
                return httpx.Response(201, json={"content": info}, request=req)
            assert path.endswith("/issues")
            issues.append(data)
            if len(issues) == 1:
                return httpx.Response(503, json={"message": "unavailable"}, request=req)
            return httpx.Response(201, json={"html_url": "https://github.com/org/repo/issues/1"}, request=req)

        monkeypatch.setattr(gh.client, "send", request)
        async with chat.app:
            chat.create.return_value = issue_json_response(body="截图说明")
            await chat.send("/issue", reply_to_message=reply)
            assert not requests
            assert "不会打码" in chat.sent[-1]["text"]
            publish = chat.sent[-1]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]
            await chat.click(data=publish)
            assert chat.bot.store.get_draft(1).status == "pending"
            await chat.click(data=publish)
            await chat.click(data=publish)
            assert chat.bot.store.get_draft(1).status == "created"
            assert len(issues) == 2 and issues[0] == issues[1]
            assert issues[1]["body"] == (
                "截图说明\n\n![引用的截图](https://github.com/org/repo/blob/huginn-issue-images/img.jpg?raw=true)"
            )
        await gh.close()

    asyncio.run(run())


def test_quoted_image_upload_failure_and_text_only(chat):
    async def run():
        gh = SimpleNamespace(
            upload_issue_image=AsyncMock(side_effect=RuntimeError("denied")),
            search_issues=AsyncMock(return_value=([], False)),
            create_issue=AsyncMock(return_value="https://github.com/org/repo/issues/1"),
        )
        chat.bot.github = gh
        chat.results["quoted.jpg"] = make_image()
        reply = {
            "message_id": 77, "date": 150, "chat": {"id": OWNER, "type": "private"},
            "photo": photo("quoted"),
        }
        async with chat.app:
            chat.create.return_value = issue_tool_response(body="文字说明")
            await chat.send("创建一个 issue", reply_to_message=reply)
            keyboard = chat.sent[-1]["reply_markup"]["inline_keyboard"]
            await chat.click(data=keyboard[1][0]["callback_data"])
            gh.create_issue.assert_not_awaited()
            assert chat.bot.store.get_draft(1).status == "pending"
            await chat.click()
            assert gh.create_issue.await_args.args[1] == "文字说明"
            await chat.send("创建一个 issue", reply_to_message={**reply, "has_protected_content": True})
            await chat.click(data="d:2:image")
            assert chat.bot.store.get_draft(2).status == "pending"
            gh.upload_issue_image.assert_awaited_once()
            gh.create_issue.assert_awaited_once()

    asyncio.run(run())


@TEAM
def test_issues_private_pagination_access_and_edit(chat):
    async def run():
        def get_issue(n):
            if n == 8:
                raise GitHubError("private failure details")
            return GitHubIssue(n, f"标题 <{n}>", "原文", ["bug"], "v1", "closed" if n == 9 else "open")

        gh = SimpleNamespace(get_issue=AsyncMock(side_effect=get_issue), update_issue=AsyncMock())
        for admin in chat.bot.admins.values():
            admin.github = gh
        repo = chat.bot.cfg.github_repo

        def submit(store, creator, number, target=repo):
            draft = store.add_draft(store.add_job("来源", "材料"), "旧标题", "旧正文", [], creator_id=creator)
            store.mark_created(draft.id, f"https://github.com/{target}/issues/{number}")

        for number in [1, 7, 8, 9, 10, 6]:
            submit(chat.bot.store, GUEST, number)
        submit(chat.bot.store, GUEST, 100, "another/repo")
        submit(chat.bot.admins[ADMIN2].store, ADMIN2, 11)
        submit(chat.bot.store, ADMIN2, 12)
        async with chat.app:
            await chat.send("/issues", user=GUEST2)
            assert "没有找到提交记录" in chat.sent[-1]["text"]
            await chat.send("/issues all", user=GUEST)
            assert "只有管理员" in chat.sent[-1]["text"]
            gh.get_issue.assert_not_awaited()

            await chat.send("@HuginnBot 列出我提交过的 issue", -1, user=GUEST, mention="@HuginnBot")
            listing, notice = chat.messages[-2:]
            assert listing["chat"]["id"] == GUEST and notice["chat"]["id"] == -1
            assert "标题" not in notice["text"] and "私聊" in notice["text"]
            assert "#10 · 开放中 · 标题 &lt;10&gt;" in listing["text"]
            assert "#9 · 已关闭" in listing["text"] and "#8 · 暂时无法获取详情" in listing["text"]
            assert [call.args[0] for call in gh.get_issue.await_args_list] == [10, 9, 8, 7, 6]
            rows = listing["reply_markup"]["inline_keyboard"]
            assert rows[0][0]["url"] == f"https://github.com/{repo}/issues/10"
            assert rows[-1][0]["text"] == "下一页"
            await chat.click(listing, user=GUEST, data="i:all:0")
            await chat.click(listing, user=GUEST2, data="i:mine:1")
            await chat.click(listing, user=GUEST, data="i:edit:11")
            assert not chat.calls["editMessageText"] and len(chat.messages) == 4
            await chat.click(listing, user=GUEST, data=rows[-1][0]["callback_data"])
            page = chat.calls["editMessageText"][-1].parameters
            assert "第 2 页" in page["text"] and "#1 ·" in page["text"]
            back = page["reply_markup"]["inline_keyboard"][-1][0]
            assert back["text"] == "上一页"
            await chat.click(listing, user=GUEST, data=back["callback_data"])
            assert "第 1 页" in chat.calls["editMessageText"][-1].parameters["text"]

            await chat.click(listing, user=GUEST, column=1)
            prompt = chat.messages[-1]
            assert "编辑 #10" in prompt["text"]
            assert chat.sent[-1]["reply_markup"]["force_reply"]
            chat.create.assert_not_awaited()
            chat.create.return_value = issue_json_response(title="改后的标题", body=None, labels=["bug"])
            await chat.send("修改标题", user=GUEST, reply=prompt["message_id"])
            assert "确认更新 #10" in chat.sent[-1]["reply_markup"]["inline_keyboard"][0][0]["text"]
            gh.update_issue.assert_not_awaited()
            await chat.click(user=GUEST)
            gh.update_issue.assert_awaited_once_with(get_issue(10), title="改后的标题", body="原文", labels=["bug"])

            await chat.send("我的 issues", user=ADMIN2)
            mine = chat.messages[-1]
            assert "#12 ·" in mine["text"] and "#11 ·" in mine["text"] and "#10 ·" not in mine["text"]
            switch = mine["reply_markup"]["inline_keyboard"][-1][0]
            await chat.click(mine, user=ADMIN2, data=switch["callback_data"])
            everything = chat.calls["editMessageText"][-1].parameters["text"]
            assert "#12 ·" in everything and "#11 ·" in everything and "#10 ·" in everything
            await chat.send("/issues all")
            assert chat.sent[-1]["text"] == everything

    asyncio.run(run())


@TEAM
def test_edit_existing_issue_by_creator_and_admin(chat):
    async def run():
        original = GitHubIssue(23, "旧标题", "原文\n![旧图](https://example.org/a.jpg)", ["custom"], "v1", "open")
        gh = SimpleNamespace(get_issue=AsyncMock(return_value=original), update_issue=AsyncMock())
        for admin in chat.bot.admins.values():
            admin.github = gh
        store = chat.bot.store
        draft = store.add_draft(store.add_job("群", "材料"), "旧草稿", "旧正文", [], creator_id=GUEST, tg_chat_id=-1)
        store.set_draft_message(draft.id, 77)
        url = f"https://github.com/{chat.bot.cfg.github_repo}/issues/23"
        store.mark_created(draft.id, url)
        async with chat.app:
            await chat.send("/edit 23 修改标题", user=GUEST2)
            await chat.send("/edit 24 修改标题", user=GUEST)
            gh.get_issue.assert_not_awaited()
            assert "只能编辑自己" in chat.sent[-1]["text"]
            chat.create.return_value = issue_json_response(title="新标题", body=None, labels=["custom", "bug"])
            await chat.send("改标题并添加 bug 标签", -1, user=GUEST, topic=7, reply=77)
            preview = chat.messages[-1]
            assert "旧标题 → 新标题" in preview["text"] and "custom, bug" in preview["text"]
            assert "旧图" in chat.create.await_args.kwargs["input"]
            await chat.click(preview, user=GUEST2)
            await chat.click(preview, user=ADMIN2)
            gh.update_issue.assert_not_awaited()
            await chat.click(preview, user=GUEST)
            await chat.click(preview, user=GUEST)
            gh.update_issue.assert_awaited_once_with(
                original, title="新标题", body=original.body, labels=["custom", "bug"],
            )
            await chat.send("/edit #23 修改标题", user=GUEST)
            await chat.click(user=GUEST, column=1)
            await chat.click(user=GUEST)
            assert gh.update_issue.await_count == 1

            chat.create.return_value = issue_json_response(title=None, body="修改后的正文", labels=[])
            await chat.send("修改 #23 的正文，清空标签", user=ADMIN2)
            assert "+修改后的正文" in chat.sent[-1]["text"]
            await chat.click(user=ADMIN2)
            gh.update_issue.assert_awaited_with(original, title=original.title, body="修改后的正文", labels=[])
            assert not store.owns_issue(ADMIN2, url)

    asyncio.run(run())


def test_edit_screenshot_and_conflict(chat):
    async def run():
        original = GitHubIssue(42, "标题", "旧正文", ["bug"], "v1", "open")
        gh = SimpleNamespace(
            get_issue=AsyncMock(return_value=original), update_issue=AsyncMock(),
            upload_issue_image=AsyncMock(return_value="https://example.org/screen.jpg"),
        )
        chat.bot.github = gh
        chat.results["screen.jpg"] = make_image()
        reply = {
            "message_id": 88, "date": 150, "chat": {"id": OWNER, "type": "private"}, "photo": photo("screen"),
        }
        async with chat.app:
            await chat.send("/edit 42", reply_to_message={**reply, "has_protected_content": True})
            assert "受保护" in chat.sent[-1]["text"]
            chat.create.return_value = SimpleNamespace(status="completed", output_text='{"risks":[]}')
            await chat.send("/edit 42", reply_to_message=reply)
            assert "1 张截图" in chat.sent[-1]["text"]
            assert chat.create.await_args.kwargs["text"]["format"]["name"] == "screenshot_privacy"
            gh.upload_issue_image.assert_not_awaited()
            gh.get_issue.return_value = GitHubIssue(42, "已更新", "新内容", [], "v2", "open")
            await chat.click()
            assert "已发生变化" in chat.calls["editMessageText"][-1].parameters["text"]
            gh.upload_issue_image.assert_not_awaited()
            gh.update_issue.assert_not_awaited()

            gh.get_issue.return_value = original
            await chat.send(None, photo=photo("screen"), caption="/edit 42")
            await chat.click()
            gh.upload_issue_image.assert_awaited_once()
            gh.update_issue.assert_awaited_once_with(
                original, title="标题", body="旧正文\n\n![补充截图](https://example.org/screen.jpg)", labels=["bug"],
            )
            gh.update_issue.side_effect = IssueConflict("stale")
            chat.create.return_value = issue_json_response(title="新标题", body=None, labels=["bug"])
            await chat.send("/edit 42 更新标题")
            await chat.click()
            assert "已发生变化" in chat.calls["editMessageText"][-1].parameters["text"]

    asyncio.run(run())


def test_missing_fields_change_on_reply_without_publishing_questions(chat):
    async def run():
        async with chat.app:
            chat.create.return_value = issue_tool_response(
                title="[vpn] 启动崩溃", body="启动崩溃", labels=["bug"], missing=["设备型号", "系统版本"],
            )
            await chat.send("创建 issue：启动就崩溃")
            assert "请回复这条草稿补充：设备型号、系统版本。" in chat.sent[-1]["text"]
            assert "复现步骤" not in chat.sent[-1]["text"]
            chat.create.return_value = issue_json_response(body="Mate 70 启动崩溃", labels=["bug"], missing=["系统版本"])
            await chat.send("Mate 70", reply=chat.messages[-1]["message_id"])
            assert "请回复这条草稿补充：系统版本。" in chat.sent[-1]["text"]
            assert "Mate 70" in chat.create.await_args.kwargs["input"]
            chat.create.return_value = issue_json_response(body="Mate 70 鸿蒙 6 启动崩溃", labels=["bug"])
            await chat.send("鸿蒙 6", reply=chat.messages[-1]["message_id"])
            assert "请回复这条草稿补充" not in chat.sent[-1]["text"]
            assert chat.bot.store.get_draft(1).body == "Mate 70 鸿蒙 6 启动崩溃"

    asyncio.run(run())


def test_sensitive_screenshot_cannot_be_published_or_added_to_existing_issue(chat):
    async def run():
        gh = publishing_github(99)
        gh.get_issue = AsyncMock(return_value=GitHubIssue(42, "原题", "原文", [], "v1", "open"))
        gh.upload_issue_image = AsyncMock()
        chat.bot.github = gh
        chat.results["screen.jpg"] = make_image()
        reply = {
            "message_id": 77, "date": 150, "chat": {"id": OWNER, "type": "private"}, "photo": photo("screen"),
        }
        risks = ["IP 地址", "订阅地址"]
        async with chat.app:
            chat.create.return_value = issue_json_response(risks=risks)
            await chat.send("/issue", reply_to_message=reply)
            assert "IP 地址、订阅地址" in chat.sent[-1]["text"]
            assert "带引用图创建" not in str(chat.sent[-1]["reply_markup"])
            await chat.click(data="d:1:image")
            gh.create_issue.assert_not_awaited()
            await chat.click()
            gh.create_issue.assert_awaited_once()
            assert "订阅地址" not in gh.create_issue.await_args.args[1]
            chat.create.return_value = SimpleNamespace(status="completed", output_text=json.dumps({"risks": risks}))
            await chat.send("/edit 42", reply_to_message=reply)
            assert "遮挡" in chat.sent[-1]["text"] and not chat.sent[-1].get("reply_markup")
            gh.upload_issue_image.assert_not_awaited()

    asyncio.run(run())


def test_historical_fix_reaches_chat_with_verified_source(chat):
    async def run():
        issue = GitHubIssue(12, "启动失败", "更新至 3.0 后恢复", [], "v1", "closed")
        gh = SimpleNamespace(repo=chat.bot.cfg.github_repo, search_issues=AsyncMock(return_value=([issue], False)))
        chat.bot.github = gh
        request = SimpleNamespace(type="function_call", name="search_resolved_issues", arguments='{"keywords":"启动失败"}')
        chat.create.side_effect = [
            SimpleNamespace(status="completed", output=[request]),
            SimpleNamespace(status="completed", output_text=json.dumps({
                "answer": "之前的案例更新至 3.0 后恢复。", "citations": [{"source": 1, "quote": issue.body}],
            })),
        ]
        async with chat.app:
            await chat.send("启动失败，以前有人解决过吗？")
            gh.search_issues.assert_awaited_once_with("启动失败", per_page=5, completed_only=True)
            assert "tools" not in chat.create.await_args.kwargs
            assert "3.0" in chat.sent[-1]["text"] and "/issues/12" in chat.sent[-1]["text"]
            assert chat.bot.store.get_draft(1) is None

    asyncio.run(run())


def test_issue_command_text_reply_album_and_errors(chat):
    async def run():
        chat.bot._album_delay = 0.01
        chat.results["p1.jpg"] = make_image("red")
        chat.results["p2.jpg"] = make_image("blue")
        async with chat.app:
            # Empty /issue gives usage help without calling LLM.
            await chat.send("/issue")
            assert not chat.create.await_count
            assert "/issue" in chat.sent[-1]["text"]

            # Direct /issue text command redacts PII and uses structured JSON output.
            chat.create.return_value = issue_json_response(
                title="[ui] 设计 App 图标",
                body="### 需求\n新图标及应用内切换",
                labels=["enhancement", "needs-device"],
            )
            await chat.send("/issue@HuginnBot 设计新图标，服务器 8.8.8.8")
            kwargs = chat.create.await_args.kwargs
            assert kwargs["text"]["format"]["name"] == "issue_draft"
            assert "tools" not in kwargs
            assert "8.8.8.8" not in kwargs["input"] and "[IP]" in kwargs["input"]
            assert chat.bot.store.get_draft(1).title == "[ui] 设计 App 图标"
            assert "GITHUB_TOKEN" in chat.sent[-1]["text"]  # fixture unsets GITHUB_TOKEN

            # Replying to a text+photo message with bare /issue uses the replied content.
            reply_msg = {
                "message_id": 77, "date": 150, "chat": {"id": OWNER, "type": "private"},
                "photo": photo("p1"), "caption": "这是旧图标截图 1.1.1.1",
            }
            await chat.send("/issue", reply_to_message=reply_msg)
            parts = chat.create.await_args.kwargs["input"][0]["content"]
            assert "这是旧图标截图 [IP]" in parts[0]["text"]
            assert any(p["type"] == "input_image" for p in parts)
            assert chat.bot.store.job_images(chat.bot.store.get_draft(2).job_id) == [(1, "p1")]

            # Photo album with /issue caption attaches all photos in the album.
            await asyncio.gather(
                chat.send(None, photo=photo("p1"), caption="/issue 对比两版图标", media_group_id="iss1"),
                chat.send(None, photo=photo("p2"), media_group_id="iss1"),
            )
            parts = chat.create.await_args.kwargs["input"][0]["content"]
            assert "对比两版图标" in parts[0]["text"]
            assert sum(1 for p in parts if p["type"] == "input_image") == 2
            assert chat.bot.store.job_images(chat.bot.store.get_draft(3).job_id) == [(1, "p1"), (2, "p2")]

            # /issue@OtherBot caption is ignored.
            calls_before = chat.create.await_count
            await chat.send(None, photo=photo("p1"), caption="/issue@OtherBot 忽略")
            assert chat.create.await_count == calls_before

            # Download error and LLM failure report clear messages without leaking internal details.
            chat.results["getFile"] = BadRequest("secret path")
            await chat.send(None, photo=photo("missing"), caption="/issue 截图")
            assert "下载图片" in chat.sent[-1]["text"] and "secret" not in chat.sent[-1]["text"]
            chat.results["getFile"] = {"file_id": "file", "file_unique_id": "unique", "file_path": "photos/test.jpg"}

            chat.create.side_effect = RuntimeError("internal detail")
            await chat.send("/issue 触发报错")
            assert "暂时无法生成" in chat.sent[-1]["text"] and "internal" not in chat.sent[-1]["text"]

            chat.create.side_effect = None
            chat.create.return_value = issue_json_response(title="  ", body="内容")
            await chat.send("/issue 空标题")
            assert "暂时无法生成" in chat.sent[-1]["text"]
            assert chat.bot.store.get_draft(4) is None

    asyncio.run(run())


def test_draft_issue_rejects_invalid_tool_payloads_and_unauthorized_sources(chat):
    async def run():
        async with chat.app:
            # Unauthorized users, edits, channels, anonymous group admins and forwards cannot run /issue.
            await chat.send("/issue 陌生人", user=STRANGER)
            await chat.send("/issue 群陌生人", -1, user=STRANGER)
            await chat.send("/issue 编辑", edit=True)
            await chat.send("/issue 群编辑", -1, edit=True)
            await chat.send("/issue 频道", sender_chat={"type": "channel", "id": -10})
            await chat.send("/issue 匿名管理员", -1, sender_chat={"type": "supergroup", "id": -1})
            await chat.send("/issue 群转发", -1, forward_origin=FORWARD)
            assert not chat.sent and not chat.create.await_count

            # Forwarded /issue text or photo in admin private chat enters inbox instead of drafting.
            await chat.send("/issue 转发命令", forward_origin=FORWARD)
            await chat.send(None, photo=photo("fwd"), caption="/issue 转发图", forward_origin=FORWARD)
            assert chat.bot.store.inbox_count() == 2 and not chat.create.await_count

            # Malformed draft_issue tool calls fail gracefully without creating drafts.
            bad_calls = [
                SimpleNamespace(type="function_call", name="draft_issue", arguments=json.dumps({"title": "t"})),
                SimpleNamespace(
                    type="function_call", name="draft_issue",
                    arguments=json.dumps({"title": "t", "body": "b", "labels": "enhancement"}),
                ),
                SimpleNamespace(
                    type="function_call", name="draft_issue",
                    arguments=json.dumps({"title": " ", "body": "b", "labels": []}),
                ),
                SimpleNamespace(
                    type="function_call", name="draft_issue",
                    arguments=json.dumps({"title": "t", "body": "", "labels": []}),
                ),
            ]
            for bad in bad_calls:
                chat.create.return_value = SimpleNamespace(status="completed", output=[bad], output_text="ignore")
                await chat.send("建一个 issue")
                assert "请稍后再试" in chat.sent[-1]["text"]
            assert chat.bot.store.get_draft(1) is None

    asyncio.run(run())


@TEAM
def test_group_natural_language_issue_flow_and_permissions(chat):
    async def run():
        gh = publishing_github(88)
        chat.bot.github = gh
        chat.results["bug1.jpg"] = make_image("crimson")
        chat.results["fix1.jpg"] = make_image("gold")
        chat.bot.store.enable_chat(-1, "绝密内测群名")
        async with chat.app:
            # A group member can ask for a draft but does not own anyone else's card.
            await chat.send("@HuginnBot 创建一个 issue", -1, user=STRANGER, topic=7, mention="@HuginnBot")
            assert chat.create.await_count == 1
            assert "draft_issue" in {tool["name"] for tool in chat.create.await_args.kwargs["tools"]}

            # Authorized chat user replies to another member's bug message (text + photo) with @mention.
            bug_msg = {
                "message_id": 55, "date": 150, "chat": {"id": -1, "type": "supergroup"},
                "from": {"id": 777, "first_name": "Member", "is_bot": False},
                "photo": photo("bug1"), "caption": "Mate 70 开启 TUN 后 8.8.8.8 报错",
            }
            chat.create.return_value = issue_tool_response(
                title="[vpn] TUN 模式报错",
                body="### 复现步骤与现象\nMate 70 开启 TUN 报错",
                labels=["bug", "needs-device"],
            )
            trigger_mid = await chat.send(
                "@HuginnBot 把这条整理成 issue",
                -1, user=GUEST, topic=7, mention="@HuginnBot", reply_to_message=bug_msg,
            )

            params = chat.create.await_args.kwargs
            assert [t["name"] for t in params["tools"]] == ["draft_issue", "search_resolved_issues"]
            assert "绝密内测群名" not in str(params)
            user_parts = params["input"][-1]["content"]
            assert "Mate 70 开启 TUN 后 [IP] 报错" in user_parts[0]["text"]
            assert "8.8.8.8" not in user_parts[0]["text"]
            assert any(p["type"] == "input_image" for p in user_parts)

            # Confirmable draft card is sent in the original group & topic, replying to the trigger message.
            draft_msg = chat.messages[-1]
            assert draft_msg["chat"]["id"] == -1
            assert chat.sent[-1]["message_thread_id"] == 7
            assert chat.sent[-1]["reply_parameters"]["message_id"] == trigger_mid
            assert "草稿 #1" in draft_msg["text"] and "仅发起人或管理员可操作" in draft_msg["text"]
            assert not gh.create_issue.await_count

            draft = chat.bot.store.get_draft(1)
            assert draft is not None
            assert (draft.tg_chat_id, draft.tg_thread_id, draft.creator_id) == (-1, 7, GUEST)
            assert chat.bot.store.job_images(draft.job_id) == [(1, "bug1")]
            # Bot-directed message was not recorded as ordinary group chatter.
            recorded = chat.bot.store.fetch_messages(-1, Range(count=10, label=""))
            assert not recorded

            # Follow-up in the same group/topic knows draft is still awaiting confirmation.
            chat.create.return_value = SimpleNamespace(status="completed", output_text="还没提交，等确认。")
            await chat.send("提交了吗？", -1, user=GUEST, topic=7, reply=999)
            assert "尚未提交到 GitHub" in chat.create.await_args.kwargs["input"][1]["content"]

            # Stranger and another chat user (non-creator, non-admin) cannot click buttons or revise.
            await chat.click(draft_msg, user=STRANGER, column=0)
            await chat.click(draft_msg, user=GUEST2, column=0)
            await chat.click(draft_msg, user=GUEST2, column=1)
            await chat.click(draft_msg, user=GUEST2, column=2)
            assert not gh.create_issue.await_count
            assert chat.bot.store.get_draft(1).status == "pending"
            assert "只有发起人或管理员" in chat.calls["answerCallbackQuery"][-1].parameters["text"]

            calls_before = chat.create.await_count
            await chat.send("路人乱改", -1, user=STRANGER, topic=7, reply=draft.tg_message_id)
            assert chat.create.await_count == calls_before
            await chat.send("其他成员乱改", -1, user=GUEST2, topic=7, reply=draft.tg_message_id)
            assert chat.create.await_count == calls_before
            assert "只有发起人或管理员" in chat.sent[-1]["text"]

            # Any admin (including second admin) can revise the group draft by replying (with photo & PII redaction).
            chat.create.return_value = issue_json_response(
                title="[vpn] Mate 70 TUN 报错（已补充日志）",
                body="### 复现步骤与现象\n已补充截图和日志",
                labels=["bug", "needs-device"],
            )
            revise_mid = await chat.send(
                None, -1, user=ADMIN2, topic=7,
                photo=photo("fix1"), caption="补充 1.1.1.1 日志截图", reply=draft.tg_message_id,
            )
            revise_parts = chat.create.await_args.kwargs["input"][0]["content"]
            assert any("[IP] 日志截图" in p.get("text", "") and "1.1.1.1" not in p.get("text", "") for p in revise_parts)
            assert sum(1 for p in revise_parts if p["type"] == "input_image") == 2

            new_draft_msg = chat.messages[-1]
            assert new_draft_msg["chat"]["id"] == -1
            assert chat.sent[-1]["message_thread_id"] == 7
            assert chat.sent[-1]["reply_parameters"]["message_id"] == revise_mid
            assert chat.bot.store.get_draft(1).tg_message_id == new_draft_msg["message_id"]

            # Clicking stale button on the superseded draft card is rejected.
            await chat.click(draft_msg, user=OWNER, column=0)
            assert not gh.create_issue.await_count

            # Initiator can confirm and submit to GitHub; duplicate clicks are ignored.
            await chat.click(new_draft_msg, user=GUEST, column=0)
            await chat.click(new_draft_msg, user=OWNER, column=0)
            gh.create_issue.assert_awaited_once_with(
                "[vpn] Mate 70 TUN 报错（已补充日志）",
                "### 复现步骤与现象\n已补充截图和日志",
                ["bug", "needs-device"],
            )
            assert chat.bot.store.get_draft(1).status == "created"
            assert "issues/88" in chat.calls["editMessageText"][-1].parameters["text"]
            assert chat.calls["editMessageText"][-1].parameters["chat_id"] == -1

            # Group GitHub error does not leak internal details into group chat.
            chat.create.return_value = issue_tool_response(title="[ui] 测试错误隐藏", body="### 需求\n测试")
            await chat.send("/chat 建一个 issue 测试报错", -1, user=OWNER, topic=7)
            err_draft_msg = chat.messages[-1]
            gh.create_issue.side_effect = RuntimeError("secret-token-leak")
            await chat.click(err_draft_msg, user=ADMIN2, column=0)
            edit_text = chat.calls["editMessageText"][-1].parameters["text"]
            assert "创建失败" in edit_text and "secret-token-leak" not in edit_text
            assert chat.bot.store.get_draft(2).status == "pending"
            # Admin 2 can cancel Owner's group draft, while Guest 1 cannot.
            await chat.click(err_draft_msg, user=GUEST, column=2)
            assert chat.bot.store.get_draft(2).status == "pending"
            await chat.click(err_draft_msg, user=ADMIN2, column=2)
            assert chat.bot.store.get_draft(2).status == "cancelled"

    asyncio.run(run())


@TEAM
def test_group_issue_command_album_and_reply(chat):
    async def run():
        chat.bot._album_delay = 0.01
        chat.results["g1.jpg"] = make_image("teal")
        chat.results["g2.jpg"] = make_image("navy")
        chat.bot.store.enable_chat(-1, "测试群")
        async with chat.app:
            # Empty /issue in group gives usage help in group without calling LLM.
            await chat.send("/issue", -1, user=GUEST, topic=5)
            assert not chat.create.await_count
            assert chat.sent[-1]["chat_id"] == -1 and chat.sent[-1]["message_thread_id"] == 5

            # /issue@HuginnBot text command in group by chat user.
            chat.create.return_value = issue_json_response(title="[ui] 群命令需求", body="### 需求\n群里直接提的")
            await chat.send("/issue@HuginnBot 群里直接提个需求 8.8.8.8", -1, user=GUEST, topic=5)
            assert "[IP]" in chat.create.await_args.kwargs["input"] and "8.8.8.8" not in chat.create.await_args.kwargs["input"]
            d1_msg = chat.messages[-1]
            assert d1_msg["chat"]["id"] == -1
            assert chat.sent[-1]["message_thread_id"] == 5
            d1 = chat.bot.store.get_draft(1)
            assert d1 is not None and (d1.tg_chat_id, d1.tg_thread_id, d1.creator_id) == (-1, 5, GUEST)

            # Single photo with /issue caption in group (and edited /issue caption ignored).
            await chat.send(None, -1, user=ADMIN2, photo=photo("g1"), caption="/issue 编辑忽略", edit=True)
            assert chat.create.await_count == 1
            await chat.send(None, -1, user=ADMIN2, photo=photo("g1"), caption="/issue@HuginnBot 单图问题")
            assert chat.create.await_count == 2
            assert chat.bot.store.job_images(chat.bot.store.get_draft(2).job_id) == [(1, "g1")]

            # Photo album with /issue caption in group attaches all images and isn't recorded.
            await asyncio.gather(
                chat.send(None, -1, user=GUEST, photo=photo("g1"), caption="/issue 相册对比", media_group_id="grp-iss"),
                chat.send(None, -1, user=GUEST, photo=photo("g2"), media_group_id="grp-iss"),
            )
            parts = chat.create.await_args.kwargs["input"][0]["content"]
            assert sum(1 for p in parts if p["type"] == "input_image") == 2
            assert chat.bot.store.job_images(chat.bot.store.get_draft(3).job_id) == [(1, "g1"), (2, "g2")]
            assert not chat.bot.store.fetch_messages(-1, Range(count=10, label=""))

            # Regen button works in group for admin/initiator and stays in original group/topic.
            chat.create.return_value = issue_json_response(title="[ui] 群命令需求（重写）", body="### 需求\n更清晰")
            await chat.click(d1_msg, user=OWNER, column=1)
            assert chat.bot.store.get_draft(1).title == "[ui] 群命令需求（重写）"
            assert chat.messages[-1]["chat"]["id"] == -1
            assert chat.sent[-1]["message_thread_id"] == 5

    asyncio.run(run())


@EXTRA
def test_guest_private_chat_issue_drafting_and_owner_isolation(chat):
    async def run():
        gh = publishing_github(91)
        chat.bot.github = gh
        chat.results["dm1.jpg"] = make_image("green")
        async with chat.app:
            # Owner has an existing private draft #1.
            chat.create.return_value = issue_tool_response(title="[ui] 管理员私聊草稿", body="### 需求\n私密")
            await chat.send("建一个 issue", user=OWNER)
            owner_draft_msg = chat.messages[-1]
            assert owner_draft_msg["chat"]["id"] == OWNER

            # Guest can draft via natural language in private chat (no bot_profile tool!).
            chat.create.return_value = issue_tool_response(title="[ui] 访客私聊草稿", body="### 需求\n访客需求")
            await chat.send("帮我创建一个 issue，优化首页卡片", user=GUEST)
            assert [t["name"] for t in chat.create.await_args.kwargs["tools"]] == ["draft_issue", "search_resolved_issues"]
            guest_draft_msg = chat.messages[-1]
            assert guest_draft_msg["chat"]["id"] == GUEST
            guest_draft = chat.bot.store.get_draft(2)
            assert guest_draft is not None and (guest_draft.tg_chat_id, guest_draft.creator_id) == (GUEST, GUEST)

            # Guest can revise their own private draft by replying with text or photo.
            chat.create.return_value = issue_json_response(title="[ui] 访客私聊草稿（修订）", body="### 需求\n带截图")
            await chat.send(None, user=GUEST, photo=photo("dm1"), caption="补充截图", reply=guest_draft.tg_message_id)
            revised_msg = chat.messages[-1]
            assert revised_msg["chat"]["id"] == GUEST
            assert chat.bot.store.get_draft(2).title == "[ui] 访客私聊草稿（修订）"

            # Owner cannot click Guest's private draft; Guest cannot click Owner's private draft even with forged data.
            await chat.click(revised_msg, user=OWNER, column=0)
            await chat.click(revised_msg, user=GUEST, data="d:1:create")
            await chat.click(owner_draft_msg, user=GUEST, column=0)
            assert not gh.create_issue.await_count
            assert chat.bot.store.get_draft(1).status == "pending"

            # Guest confirms their own private draft -> submits to GitHub.
            await chat.click(revised_msg, user=GUEST, column=0)
            gh.create_issue.assert_awaited_once_with("[ui] 访客私聊草稿（修订）", "### 需求\n带截图", ["enhancement"])
            assert chat.bot.store.get_draft(2).status == "created"

            # Guest can also use /issue (text and photo caption) in private chat.
            chat.create.return_value = issue_json_response(title="[docs] 访客命令", body="### 需求\n说明")
            await chat.send("/issue 补充使用文档", user=GUEST)
            assert chat.messages[-1]["chat"]["id"] == GUEST
            await chat.send(None, user=GUEST, photo=photo("dm1"), caption="/issue 带图文档")
            assert chat.messages[-1]["chat"]["id"] == GUEST
            assert chat.bot.store.job_images(chat.bot.store.get_draft(4).job_id) == [(1, "dm1")]

    asyncio.run(run())


@SECOND_ADMIN
def test_equal_admins_have_isolated_direct_issue_drafts(chat):
    async def run():
        gh = publishing_github(7)
        chat.bot.github = gh
        second = chat.bot.admins[GUEST]
        second.github = gh
        async with chat.app:
            chat.create.return_value = issue_tool_response(title="[ui] 管理员二的草稿", body="### 需求\n测试")
            await chat.send("创建一个 issue，测试多管理员", user=GUEST)
            draft_msg = chat.messages[-1]
            assert draft_msg["chat"]["id"] == GUEST
            assert second.store.get_draft(1).title == "[ui] 管理员二的草稿"
            assert chat.bot.store.get_draft(1) is None

            # Original owner cannot click second admin's draft button.
            await chat.click(draft_msg, user=OWNER, column=0)
            assert not gh.create_issue.await_count

            # Second admin can confirm and submit their own draft.
            await chat.click(draft_msg, user=GUEST, column=0)
            assert gh.create_issue.await_count == 1
            assert second.store.get_draft(1).status == "created"

            # Second admin can also use /issue directly.
            chat.create.return_value = issue_json_response(title="[docs] 更新说明", body="### 需求\n更新文档")
            await chat.send("/issue 更新说明", user=GUEST)
            assert chat.messages[-1]["chat"]["id"] == GUEST
            assert second.store.get_draft(2).title == "[docs] 更新说明"

    asyncio.run(run())
