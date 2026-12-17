"""Profile actions must cross the real command filters and a one-use owner confirmation."""

import asyncio
import base64
import io
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PIL import Image
from telegram.error import BadRequest

from huginn.profile import DEFAULT_MENU, PROFILE_COMMANDS, square_jpeg

PHOTO = {"file_id": "file", "file_unique_id": "unique", "width": 960, "height": 800}
FORWARD = {"type": "user", "date": 100, "sender_user": {"id": 3, "is_bot": False, "first_name": "User"}}


def tool(action, value="", name="bot_profile"):
    args = json.dumps({"action": action, "value": value})
    call = SimpleNamespace(type="function_call", name=name, arguments=args)
    return SimpleNamespace(status="completed", output=[call], output_text="已执行，忽略预览")


def image_bytes(fmt="PNG"):
    buf = io.BytesIO()
    Image.new("RGB", (720, 400), "navy").save(buf, fmt)
    return buf.getvalue()


def test_private_tool_requires_matching_owner_preview_and_consumes_once(chat):
    async def run():
        async with chat.app:
            chat.create.return_value = tool("setname", "渡鸦")
            await chat.send("把你的名字改成渡鸦")
            params = chat.create.await_args.kwargs
            assert params["parallel_tool_calls"] is False
            assert params["tools"][0]["name"] == "bot_profile"
            preview = chat.messages[-1]
            assert "渡鸦" in preview["text"] and "已执行" not in preview["text"]
            await chat.click(preview, user=123)
            await chat.click({**preview, "message_id": 101})
            await chat.click({**preview, "chat": {"id": -1, "type": "group"}})
            await chat.click(preview, data="p:apply:forged")
            assert not chat.calls["setMyName"]
            await asyncio.gather(chat.click(preview), chat.click(preview))
            assert [c.parameters for c in chat.calls["setMyName"]] == [{"name": "渡鸦"}]
            assert not chat.bot.profile.pending

    asyncio.run(run())


def test_profile_tools_never_available_in_groups_forwards_or_edits(chat):
    async def run():
        async with chat.app:
            for command in PROFILE_COMMANDS:
                await chat.send("/" + command, -1)
                await chat.send("/" + command, user=123)
                await chat.send("/" + command, edit=True)
                await chat.send("/" + command, sender_chat={"type": "channel", "id": -10})
            assert not chat.sent and not chat.create.await_count
            await chat.send("/removeavatar", forward_origin=FORWARD)
            await chat.send(None, photo=[PHOTO], caption="换头像", forward_origin=FORWARD)
            assert chat.bot.store.inbox_count() == 2 and not chat.calls["getFile"]
            chat.create.return_value = tool("removeavatar")
            await chat.send("/chat 删除头像", -1)
            assert [t["name"] for t in chat.create.await_args.kwargs["tools"]] == ["draft_issue"]
            for invalid in (tool("setname", 4), tool("exec"), tool("removeavatar", name="arbitrary")):
                chat.create.return_value = invalid
                await chat.send("你好")
            assert not chat.bot.profile.pending and not chat.calls["removeMyProfilePhoto"]

    asyncio.run(run())


@pytest.mark.parametrize("command, api, parameters", [
    ("/setname@HuginnBot 渡鸦 空格", "setMyName", {"name": "渡鸦 空格"}),
    ("/setbio 个人简介", "setMyShortDescription", {"short_description": "个人简介"}),
    ("/setbio -", "setMyShortDescription", {"short_description": ""}),
    ("/setdescription 欢迎\n第二行", "setMyDescription", {"description": "欢迎\n第二行"}),
    ("/setdescription -", "setMyDescription", {"description": ""}),
    ("/removeavatar", "removeMyProfilePhoto", {}),
])
def test_command_changes_after_confirmation(chat, command, api, parameters):
    async def run():
        async with chat.app:
            await chat.send(command)
            assert not chat.calls[api] and not chat.create.await_count
            await chat.click()
            assert len(chat.calls[api]) == 1
            assert chat.calls[api][0].parameters == parameters

    asyncio.run(run())


def test_profile_read_limits_expiration_and_cancel(chat):
    async def run():
        async with chat.app:
            await chat.send("/profile")
            assert all(s in chat.sent[-1]["text"] for s in ("Huginn", "简介", "欢迎", "未设置", "/genavatar"))
            for invalid in ("/setname", "/setname " + "a" * 65, "/setbio " + "b" * 121,
                            "/setdescription " + "c" * 513, "/setavatar", "/menu unknown", "/genavatar"):
                await chat.send(invalid)
                assert "reply_markup" not in chat.sent[-1]
            await chat.send("/removeavatar")
            msg = chat.messages[-1]
            await chat.click(msg, column=1)
            await chat.click(msg)
            assert not chat.bot.profile.pending
            await chat.send("/removeavatar")
            pending = chat.bot.profile.pending
            key = next(iter(pending))
            pending[key] = replace(pending[key], expires=0)
            await chat.click()
            assert not chat.calls["removeMyProfilePhoto"]
            assert not chat.create.await_count

    asyncio.run(run())


def test_avatar_preview_and_multipart_upload(chat):
    async def run():
        async with chat.app:
            chat.results["test.jpg"] = image_bytes("JPEG")
            await chat.send(None, photo=[PHOTO], caption="用这张当头像")
            assert not chat.calls["setMyProfilePhoto"] and not chat.create.await_count
            assert not chat.bot.store.inbox_count()
            preview = chat.calls["sendPhoto"][0].multipart_data["photo"][1]
            with Image.open(io.BytesIO(preview)) as im:
                assert im.size == (640, 640) and im.format == "JPEG"
            await chat.click()
            upload = chat.calls["setMyProfilePhoto"][0]
            photo = upload.parameters["photo"]
            assert photo["type"] == "static" and photo["photo"].startswith("attach://")
            assert upload.multipart_data[photo["photo"][9:]] == ("avatar.jpg", preview, "image/jpeg")

    asyncio.run(run())


def test_reply_to_photo_and_invalid_image(chat):
    async def run():
        async with chat.app:
            chat.results["test.jpg"] = image_bytes()
            reply = {"message_id": 88, "date": 155, "chat": {"id": 42, "type": "private"}, "photo": [PHOTO]}
            chat.create.return_value = tool("setavatar", "https://example.invalid/never-fetch")
            await chat.send("换这张头像", reply_to_message=reply)
            assert chat.calls["getFile"][-1].parameters == {"file_id": "file"}
            assert "file_id" not in str(chat.create.await_args)
            await chat.click(column=1)
            chat.results["test.jpg"] = b"bad"
            await chat.send("/setavatar", reply_to_message=reply)
            assert "JPG" in chat.sent[-1]["text"] and not chat.bot.profile.pending
            await chat.send(None, document={**PHOTO, "mime_type": "image/png", "file_size": 12_000_000},
                            caption="/setavatar")
            assert "10 MB" in chat.sent[-1]["text"]
            assert len(chat.calls["getFile"]) == 2
            assert not chat.calls["setMyProfilePhoto"]

    asyncio.run(run())


def test_generate_needs_two_separate_confirmations(chat):
    async def run():
        async with chat.app:
            chat.create.return_value = tool("genavatar", "渡鸦 8.8.8.8")
            image = SimpleNamespace(b64_json=base64.b64encode(image_bytes()).decode())
            chat.generate.return_value = SimpleNamespace(data=[image])
            await chat.send("请画一只渡鸦作头像")
            assert "费用" in chat.sent[-1]["text"]
            assert not chat.generate.await_count
            proposal = chat.messages[-1]
            await chat.click(proposal)
            assert chat.generate.await_count == 1
            assert "渡鸦 [IP]" in chat.generate.await_args.kwargs["prompt"]
            assert not chat.calls["setMyProfilePhoto"] and len(chat.calls["sendPhoto"]) == 1
            await chat.click(proposal)
            assert chat.generate.await_count == 1
            await chat.click()
            assert len(chat.calls["setMyProfilePhoto"]) == 1
            chat.generate.side_effect = RuntimeError("secret detail")
            await chat.send("/genavatar 极光")
            await chat.click()
            assert "失败" in chat.sent[-1]["text"] and "secret" not in chat.sent[-1]["text"]
            assert len(chat.calls["setMyProfilePhoto"]) == 1

    asyncio.run(run())


def test_menu_is_scoped_persistent_and_resettable(chat):
    async def run():
        async with chat.app:
            await chat.send("/menu")
            assert "当前菜单" in chat.sent[-1]["text"]
            await chat.send("/menu /profile chat")
            await chat.click()
            assert chat.bot.store.command_menu(42) == ["profile", "chat"]
            await chat.send("/start")
            for call in chat.calls["setMyCommands"]:
                assert call.parameters["scope"] == {"type": "chat", "chat_id": 42}
                assert [c["command"] for c in call.parameters["commands"]] == ["profile", "chat"]
            await chat.send("/menu reset")
            await chat.click()
            assert chat.bot.store.command_menu(42) is None
            assert tuple(c["command"] for c in chat.calls["setMyCommands"][-1].parameters["commands"]) == DEFAULT_MENU
            chat.results["setMyCommands"] = BadRequest("private details")
            await chat.send("/menu help")
            await chat.click()
            assert "未能确认" in chat.sent[-1]["text"] and "private details" not in chat.sent[-1]["text"]
            assert chat.bot.store.command_menu(42) is None

    asyncio.run(run())


def test_leave_requires_local_group_selection_and_confirmation(chat):
    async def run():
        async with chat.app:
            chat.bot.store.enable_chat(-9, "群昵称")
            chat.create.return_value = tool("leave", "-12345")
            await chat.send("退群")
            assert "群昵称" not in str(chat.create.await_args)
            choices = chat.messages[-1]
            await chat.click(choices, data="p:group:-12345")
            assert not chat.bot.profile.pending
            await chat.click(choices)
            assert "群昵称" in chat.sent[-1]["text"] and not chat.calls["leaveChat"]
            await chat.click()
            assert chat.calls["leaveChat"][0].parameters == {"chat_id": -9}
            assert not chat.bot.store.is_enabled(-9)

    asyncio.run(run())


def test_recent_picture_chats_remembers_for_avatar_and_is_forgotten_on_new_chat(chat):
    async def run():
        async with chat.app:
            chat.results["test.jpg"] = image_bytes()
            await chat.send(None, photo=[PHOTO], caption="头像显示有 bug")
            assert chat.bot.store.inbox_count() == 0
            assert chat.create.await_count == 1 and len(chat.calls["getFile"]) == 1
            content = chat.create.await_args.kwargs["input"][-1]["content"]
            assert content[0] == {"type": "input_text", "text": "头像显示有 bug"}
            assert content[1]["type"] == "input_image" and content[1]["image_url"].startswith("data:image/jpeg;base64,")
            await chat.send(None, photo=[{**PHOTO, "file_id": "forwarded"}], forward_origin=FORWARD)
            assert chat.bot.store.inbox_count() == 1
            assert chat.bot.store.inbox()[0].image_file_id == "forwarded"
            chat.create.return_value = tool("setavatar")
            await chat.send("用我刚发的图片当头像", topic=123)
            assert len(chat.calls["getFile"]) == 1
            await chat.send("用刚才这张图片当头像")
            assert chat.calls["getFile"][-1].parameters == {"file_id": "file"}
            assert "图片可用于 setavatar" in chat.create.await_args.kwargs["instructions"]
            await chat.click(column=1)
            await chat.send("/new")
            await chat.send("/setavatar")
            assert len(chat.calls["getFile"]) == 2 and not chat.bot.profile.pending

    asyncio.run(run())


def test_avatar_conversion_composites_alpha_and_removes_metadata():
    image = Image.new("RGBA", (800, 500), (0, 0, 0, 0))
    image.paste("red", (150, 100, 650, 400))
    output = io.BytesIO()
    exif = Image.Exif()
    exif[270] = "private"
    image.save(output, "PNG", exif=exif)
    jpeg = square_jpeg(output.getvalue())
    with Image.open(io.BytesIO(jpeg)) as rendered:
        assert rendered.getpixel((1, 1)) == (255, 255, 255)
        assert rendered.getpixel((320, 320))[0] > 250
        assert not rendered.getexif() and b"private" not in jpeg


def test_newer_upload_does_not_change_an_in_flight_avatar_request(chat):
    async def run():
        started, release = asyncio.Event(), asyncio.Event()

        async def slow(**kwargs):
            last = kwargs["input"][-1]["content"]
            if last == "用刚才这张当头像":
                started.set()
                await release.wait()
                return tool("setavatar")
            return SimpleNamespace(status="completed", output_text="收到图片")

        chat.create.side_effect = slow
        chat.results["test.jpg"] = image_bytes()
        async with chat.app, asyncio.timeout(3):
            await chat.send(None, photo=[PHOTO])
            first = asyncio.create_task(chat.send("用刚才这张当头像"))
            await started.wait()
            second = asyncio.create_task(chat.send(None, photo=[{**PHOTO, "file_id": "new"}]))
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(first, second)
            assert [c.parameters["file_id"] for c in chat.calls["getFile"]] == ["file", "file", "new"]
            await chat.send("/setavatar")
            assert chat.calls["getFile"][-1].parameters == {"file_id": "new"}

    asyncio.run(run())
