"""Direct issue drafting from admin private chat (natural language tool and /issue command)."""

import asyncio
import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from telegram.error import BadRequest

OWNER = 42
GUEST = 8_000_000_001
EXTRA = pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
SECOND_ADMIN = pytest.mark.parametrize("chat", [GUEST], indirect=True)
FORWARD = {"type": "user", "date": 100, "sender_user": {"id": 3, "is_bot": False, "first_name": "User"}}


def photo(file_id="img1"):
    return [{"file_id": file_id, "file_unique_id": f"u-{file_id}", "width": 800, "height": 600}]


def make_image(color="navy", fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (600, 400), color).save(buf, fmt)
    return buf.getvalue()


def issue_tool_response(title="[ui] 设计新 App 图标", body="### 需求\n设计新图标并调研应用内切换", labels=None):
    args = json.dumps({"title": title, "body": body, "labels": ["enhancement"] if labels is None else labels})
    call = SimpleNamespace(type="function_call", name="draft_issue", arguments=args)
    return SimpleNamespace(status="completed", output=[call], output_text="已在 GitHub 创建 #999")


def issue_json_response(title="[ui] 设计新 App 图标", body="### 需求\n设计新图标", labels=None):
    payload = {"title": title, "body": body, "labels": ["enhancement"] if labels is None else labels}
    return SimpleNamespace(status="completed", output_text=json.dumps(payload))


def test_natural_language_draft_issue_creates_confirmable_draft_and_submits(chat):
    async def run():
        gh = SimpleNamespace(create_issue=AsyncMock(return_value="https://github.com/VOD-Studio/ArkClash/issues/42"))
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
            assert [t["name"] for t in params["tools"]] == ["bot_profile", "draft_issue"]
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


def test_draft_issue_rejects_invalid_tool_payloads_and_non_private_sources(chat):
    async def run():
        async with chat.app:
            # Group, edits, channels and unauthorized users cannot run /issue.
            await chat.send("/issue 群里", -1)
            await chat.send("/issue 陌生人", user=123)
            await chat.send("/issue 编辑", edit=True)
            await chat.send("/issue 频道", sender_chat={"type": "channel", "id": -10})
            assert not chat.sent and not chat.create.await_count

            # Forwarded /issue text or photo enters inbox instead of drafting.
            await chat.send("/issue 转发命令", forward_origin=FORWARD)
            await chat.send(None, photo=photo("fwd"), caption="/issue 转发图", forward_origin=FORWARD)
            assert chat.bot.store.inbox_count() == 2 and not chat.create.await_count

            # Group chat never exposes draft_issue tool and rejects unexpected tool calls.
            chat.create.return_value = issue_tool_response()
            await chat.send("/chat 创建一个 issue", -1)
            assert "tools" not in chat.create.await_args.kwargs
            assert "无法" in chat.create.await_args.kwargs["instructions"]
            assert chat.bot.store.get_draft(1) is None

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


@EXTRA
def test_guest_cannot_use_issue_command_or_tool(chat):
    async def run():
        chat.results["test.jpg"] = make_image("green")
        async with chat.app:
            await chat.send("/issue 访客命令", user=GUEST)
            await chat.send(None, user=GUEST, photo=photo("g1"), caption="/issue 访客带图")
            assert not chat.sent and not chat.create.await_count

            chat.create.return_value = issue_tool_response()
            await chat.send("帮我创建一个 issue", user=GUEST)
            assert "tools" not in chat.create.await_args.kwargs
            assert "请稍后再试" in chat.sent[-1]["text"]
            assert chat.bot.store.get_draft(1) is None

    asyncio.run(run())


@SECOND_ADMIN
def test_equal_admins_have_isolated_direct_issue_drafts(chat):
    async def run():
        gh = SimpleNamespace(create_issue=AsyncMock(return_value="https://github.com/VOD-Studio/ArkClash/issues/7"))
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
