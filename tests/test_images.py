"""End-to-end and unit tests for image vision in AI chat, albums, /s summaries and draft revisions."""

import asyncio
import base64
import io
import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from telegram.error import BadRequest

from huginn.app import Conversation
from huginn.config import Config
from huginn.llm import Summarizer
from huginn.media import MAX_IMAGE_BYTES, encode_image_data_url, image_attachment
from huginn.spec import Range

OWNER = 42
GUEST = 8_000_000_001
EXTRA = pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
FORWARD = {"type": "user", "date": 100, "sender_user": {"id": 3, "is_bot": False, "first_name": "User"}}


def photo(file_id="img1"):
    return [{"file_id": file_id, "file_unique_id": f"u-{file_id}", "width": 800, "height": 600}]


def make_image(size=(600, 400), color="navy", fmt="PNG", *, exif=None, mode="RGB"):
    buf = io.BytesIO()
    im = Image.new(mode, size, color)
    save_kw = {"exif": exif} if exif else {}
    im.save(buf, fmt, **save_kw)
    return buf.getvalue()


def analysis_response(summary="• 看了截图", issues=None):
    return SimpleNamespace(
        status="completed",
        output_text=json.dumps({"summary": summary, "issues": issues or []}),
    )


def draft_response(title="[ui] 修正", body="正文", labels=None):
    return SimpleNamespace(
        status="completed",
        output_text=json.dumps({"title": title, "body": body, "labels": labels or ["bug"]}),
    )


# media utilities


def test_encode_image_resizes_strips_exif_and_composites_alpha():
    im = Image.new("RGBA", (3000, 1500), (0, 0, 0, 0))
    im.paste((220, 20, 20, 255), (1000, 500, 2000, 1000))
    exif = Image.Exif()
    exif[270] = "secret-exif"
    buf = io.BytesIO()
    im.save(buf, "PNG", exif=exif)

    url = encode_image_data_url(buf.getvalue(), max_side=1000)
    assert url.startswith("data:image/jpeg;base64,")
    raw = base64.b64decode(url.split(",", 1)[1])
    assert b"secret-exif" not in raw
    with Image.open(io.BytesIO(raw)) as out:
        assert out.format == "JPEG" and out.size == (1000, 500)
        assert not out.getexif()
        assert out.getpixel((5, 5)) == (255, 255, 255)


def test_encode_image_rejects_oversized_invalid_and_animated():
    with pytest.raises(ValueError, match="10 MB"):
        encode_image_data_url(b"x" * (MAX_IMAGE_BYTES + 1))
    with pytest.raises(ValueError, match="JPG"):
        encode_image_data_url(b"not-an-image")
    with pytest.raises(ValueError, match="1600 万"):
        encode_image_data_url(make_image((5000, 4000), fmt="PNG"))
    buf = io.BytesIO()
    Image.new("RGB", (10, 10), "red").save(
        buf, "WEBP", save_all=True, append_images=[Image.new("RGB", (10, 10), "blue")]
    )
    with pytest.raises(ValueError, match="静态"):
        encode_image_data_url(buf.getvalue())


def test_image_attachment_filters_animations_and_non_images():
    pic = SimpleNamespace(file_id="p")
    doc_img = SimpleNamespace(file_id="d", mime_type="image/png")
    doc_pdf = SimpleNamespace(file_id="pdf", mime_type="application/pdf")
    assert image_attachment(SimpleNamespace(photo=[SimpleNamespace(file_id="small"), pic], document=None)) is pic
    assert image_attachment(SimpleNamespace(photo=(), document=doc_img, animation=None)) is doc_img
    assert image_attachment(SimpleNamespace(photo=(), document=doc_img, animation=object())) is None
    assert image_attachment(SimpleNamespace(photo=(), document=doc_pdf, animation=None)) is None


def test_conversation_bounds_history_images_while_keeping_text():
    session = Conversation()
    for i in range(4):
        session.remember(f"q{i}", f"a{i}", 60000, images=(f"u{i}a", f"u{i}b"), max_images=3)
    assert len(session.turns) == 4
    history = session.history()
    assert [h[2] for h in history] == [(), (), ("u2b",), ("u3a", "u3b")]
    assert [h[0] for h in history] == ["q0", "q1", "q2", "q3"]
    session.clear()
    assert session.history() == []


# AI chat with images


def test_private_chat_photos_documents_replies_and_history(chat):
    async def run():
        chat.results["test.jpg"] = make_image(color="crimson")
        async with chat.app:
            # Photo without caption sends default prompt + input_image and stays in history.
            await chat.send(None, photo=photo("p1"))
            assert chat.bot.store.inbox_count() == 0
            first_msg = chat.create.await_args.kwargs["input"][0]
            assert first_msg["content"][0] == {"type": "input_text", "text": "请看这张图片。"}
            assert first_msg["content"][1]["type"] == "input_image"
            assert first_msg["content"][1]["image_url"].startswith("data:image/jpeg;base64,")
            assert "p1" not in str(chat.create.await_args)

            # Follow-up text sees Turn 1's image in history.
            await chat.send("图里是什么颜色？")
            hist = chat.create.await_args.kwargs["input"]
            assert len(hist) == 3
            assert hist[0]["content"][1]["type"] == "input_image"
            assert hist[2] == {"role": "user", "content": "图里是什么颜色？"}

            # /new clears text and images.
            await chat.send("/new")
            await chat.send("新对话")
            assert chat.create.await_args.kwargs["input"] == [{"role": "user", "content": "新对话"}]

            # Uncompressed image document with /chat caption strips /chat; non-chat commands ignored; file paths kept.
            doc = {"file_id": "doc1", "file_unique_id": "ud1", "mime_type": "image/png", "file_name": "err.png"}
            await chat.send(None, document=doc, caption="/status")
            assert chat.create.await_count == 3
            await chat.send(None, document=doc, caption="/chat 8.8.8.8 报错")
            assert chat.create.await_args.kwargs["input"][-1]["content"][0]["text"] == "[IP] 报错"
            await chat.send(None, document=doc, caption="/var/log/a.log 报错")
            assert chat.create.await_args.kwargs["input"][-1]["content"][0]["text"] == "/var/log/a.log 报错"

            # Replying to a photo with empty /chat works and sends the replied photo.
            reply_photo = {"message_id": 77, "date": 150, "chat": {"id": OWNER, "type": "private"}, "photo": photo("r1")}
            await chat.send("/chat", reply_to_message=reply_photo)
            assert chat.calls["getFile"][-1].parameters == {"file_id": "r1"}
            assert chat.create.await_args.kwargs["input"][-1]["content"][1]["type"] == "input_image"

            # Corrupted image reports a clear error without calling the model.
            calls_before = chat.create.await_count
            chat.results["bad.jpg"] = b"not-a-photo"
            await chat.send(None, photo=photo("bad"), caption="看图")
            assert chat.create.await_count == calls_before
            assert "JPG" in chat.sent[-1]["text"]

    asyncio.run(run())


@EXTRA
def test_group_chat_image_triggers_and_reply_to_other_users_photo(chat):
    async def run():
        chat.results["test.jpg"] = make_image(color="green")
        chat.bot.store.enable_chat(-1, "测试群")
        async with chat.app:
            # Group photo with @mention, /chat caption, and reply-to-bot trigger AI chat and aren't recorded.
            await chat.send(None, -1, user=GUEST, photo=photo("g1"), caption="@HuginnBot 帮我看下", mention="@HuginnBot")
            assert chat.create.await_args.kwargs["input"][-1]["content"][0]["text"] == "帮我看下"
            assert chat.create.await_args.kwargs["input"][-1]["content"][1]["type"] == "input_image"
            assert [t["name"] for t in chat.create.await_args.kwargs["tools"]] == ["draft_issue"]

            await chat.send(None, -1, user=GUEST, photo=photo("g2"), caption="/chat@HuginnBot")
            assert chat.create.await_args.kwargs["input"][-1]["content"][0]["text"] == "请看这张图片。"

            await chat.send(None, -1, user=GUEST, photo=photo("g3"), reply=999)
            assert chat.create.await_count == 3

            # Replying to another user's photo with @HuginnBot or /chat attaches that user's photo.
            other_photo = {
                "message_id": 55, "date": 150, "chat": {"id": -1, "type": "supergroup"},
                "from": {"id": 777, "first_name": "Member", "is_bot": False},
                "photo": photo("other1"),
            }
            await chat.send("@HuginnBot", -1, user=GUEST, mention="@HuginnBot", reply_to_message=other_photo)
            assert chat.calls["getFile"][-1].parameters == {"file_id": "other1"}
            assert chat.create.await_count == 4

            # Edited photo caption adding @mention never triggers chat; /chat@OtherBot is ignored as chat.
            await chat.send(None, -1, user=GUEST, photo=photo("e1"), caption="@HuginnBot hi", mention="@HuginnBot", edit=True)
            await chat.send(None, -1, user=GUEST, photo=photo("o1"), caption="/chat@OtherBot hi")
            assert chat.create.await_count == 4

            # Only the non-bot-directed /chat@OtherBot message was recorded (with its image_file_id).
            recorded = chat.bot.store.fetch_messages(-1, Range(count=20, label=""))
            assert [(m.text, m.image_file_id) for m in recorded] == [("[图片] /chat@OtherBot hi", "o1")]

    asyncio.run(run())


@EXTRA
def test_albums_merge_for_chat_and_record_when_unaddressed(chat):
    async def run():
        chat.bot._album_delay = 0.01
        chat.results["a1.jpg"] = make_image(color="red")
        chat.results["a2.jpg"] = make_image(color="blue")
        chat.bot.store.enable_chat(-1, "测试群")
        async with chat.app:
            # Private album: two photos merged into a single LLM call.
            await asyncio.gather(
                chat.send(None, photo=photo("a1"), caption="对比这两张", media_group_id="priv1"),
                chat.send(None, photo=photo("a2"), media_group_id="priv1"),
            )
            assert chat.create.await_count == 1
            parts = chat.create.await_args.kwargs["input"][-1]["content"]
            assert parts[0] == {"type": "input_text", "text": "对比这两张"}
            assert [p["type"] for p in parts[1:]] == ["input_image", "input_image"]

            # Group album addressed to bot: one LLM call, not recorded.
            await asyncio.gather(
                chat.send(None, -1, user=GUEST, photo=photo("a1"), caption="@HuginnBot 看看", mention="@HuginnBot", media_group_id="grp1"),
                chat.send(None, -1, user=GUEST, photo=photo("a2"), media_group_id="grp1"),
            )
            assert chat.create.await_count == 2
            assert not chat.bot.store.fetch_messages(-1, Range(count=10, label=""))

            # Group album NOT addressed to bot: no LLM call, both recorded with file IDs.
            await asyncio.gather(
                chat.send(None, -1, user=GUEST, photo=photo("a1"), caption="截图1", media_group_id="grp2"),
                chat.send(None, -1, user=GUEST, photo=photo("a2"), media_group_id="grp2"),
            )
            assert chat.create.await_count == 2
            recorded = chat.bot.store.fetch_messages(-1, Range(count=10, label=""))
            assert [(m.text, m.image_file_id) for m in recorded] == [("[图片] 截图1", "a1"), ("[图片]", "a2")]

    asyncio.run(run())


# /s summaries and draft revisions with images


def test_group_summary_combines_feedback_with_verified_reporter_count(chat):
    async def run():
        chat.bot.store.enable_chat(-1, "群聊")
        async with chat.app:
            first = await chat.send("开 TUN 闪退", -1, user=123)
            second = await chat.send("我也闪退", -1, user=456)
            chat.create.return_value = analysis_response(issues=[
                {"title": "[vpn] 开 TUN 闪退", "body": "启动后", "labels": ["bug"],
                 "missing": ["设备型号", "系统版本"], "risks": [], "source_ids": [first]},
                {"title": "[vpn] 开 TUN 闪退", "body": "Mate 70", "labels": ["bug"],
                 "missing": ["系统版本"], "risks": [], "source_ids": [second]},
            ])
            await chat.send("/s", -1)
            draft = chat.bot.store.get_draft(1)
            assert "2 位用户提及" in draft.body and "Mate 70" in draft.body and "启动后" in draft.body
            assert "请回复这条草稿补充：系统版本。" in chat.sent[-1]["text"]
            assert chat.bot.store.get_draft(2) is None

    asyncio.run(run())


def test_group_summary_and_draft_revision_include_images_with_cap_and_fallback(chat):
    async def run():
        chat.bot.cfg = replace(chat.bot.cfg, max_summary_images=2)
        chat.bot.store.enable_chat(-1, "用户群")
        chat.results["ok1.jpg"] = make_image(color="red")
        chat.results["ok2.jpg"] = make_image(color="green")
        chat.results["bad.jpg"] = b"corrupt"

        async with chat.app:
            # Member sends 3 photos; with max_summary_images=2 only the latest 2 are fetched, and corrupt one is skipped.
            m1 = await chat.send(None, -1, user=123, photo=photo("old"), caption="很早的图")
            m2 = await chat.send(None, -1, user=123, photo=photo("bad"), caption="坏图")
            m3 = await chat.send(None, -1, user=123, photo=photo("ok1"), caption="报错截图")
            assert [m.image_file_id for m in chat.bot.store.fetch_messages(-1, Range(count=10, label=""))] == ["old", "bad", "ok1"]

            chat.create.return_value = analysis_response(
                summary="• 截图中显示 TUN 报错",
                issues=[{"title": "[vpn] TUN 报错", "body": "### 来源\nTelegram", "labels": ["bug"]}],
            )
            await chat.send("/s", -1)

            # Summary call received labeled image for m3 only ("old" capped out, "bad" skipped gracefully).
            assert [c.parameters["file_id"] for c in chat.calls["getFile"]] == ["bad", "ok1"]
            summary_input = chat.create.await_args.kwargs["input"]
            assert isinstance(summary_input, list) and summary_input[0]["role"] == "user"
            parts = summary_input[0]["content"]
            assert f"#{m1}" in parts[0]["text"] and f"#{m3}" in parts[0]["text"]
            assert parts[1] == {"type": "input_text", "text": f"消息 #{m3} 的图片："}
            assert parts[2]["type"] == "input_image"
            assert len(parts) == 3

            # Header reports 1/3 images viewed.
            edited = chat.calls["editMessageText"][-1].parameters["text"]
            assert "已看 1/3 张图" in edited

            # Replying to draft with supplemental photo passes BOTH original job image and supplemental photo to revise.
            draft = chat.bot.store.get_draft(1)
            chat.create.return_value = draft_response(title="[vpn] TUN 报错（已补充）")
            await chat.send(None, photo=photo("ok2"), caption="补充最新截图", reply=draft.tg_message_id)
            revise_parts = chat.create.await_args.kwargs["input"][0]["content"]
            texts = [p["text"] for p in revise_parts if p["type"] == "input_text"]
            images = [p for p in revise_parts if p["type"] == "input_image"]
            assert f"原始消息 #{m3} 的图片：" in texts
            assert "维护者补充的修改参考图片：" in texts
            assert len(images) == 2

    asyncio.run(run())


def test_inbox_summary_includes_forwarded_photos(chat):
    async def run():
        chat.results["fwd1.jpg"] = make_image(color="purple")
        async with chat.app:
            await chat.send(None, photo=photo("fwd1"), caption="转发报错", forward_origin=FORWARD)
            assert chat.bot.store.inbox_count() == 1
            assert chat.bot.store.inbox()[0].image_file_id == "fwd1"

            chat.create.return_value = analysis_response(summary="• 转发截图已分析")
            await chat.send("/s")
            parts = chat.create.await_args.kwargs["input"][0]["content"]
            assert parts[1] == {"type": "input_text", "text": "消息 #1 的图片："}
            assert parts[2]["type"] == "input_image"
            assert "含 1 张图" in chat.calls["editMessageText"][-1].parameters["text"]
            assert chat.bot.store.inbox_count() == 0

    asyncio.run(run())


def test_chunked_analyze_routes_images_to_matching_chunks_only():
    async def run():
        cfg = Config(
            bot_token="1:x", owner_id=1, openai_api_key="k", openai_base_url=None,
            model="gpt-test", reasoning_effort="low", github_token=None, github_repo="o/r",
            labels=("bug",), db_path=None, tz=None, retention_days=30,
            default_count=200, max_count=2000, chunk_chars=45,
        )
        seen_inputs = []

        async def fake_create(**kwargs):
            seen_inputs.append(kwargs["input"])
            if "text" in kwargs:
                return analysis_response(summary="汇总")
            return SimpleNamespace(status="completed", output_text="笔记内容")

        client = SimpleNamespace(responses=SimpleNamespace(create=AsyncMock(side_effect=fake_create)))
        llm = Summarizer(cfg, client=client)
        entries = [
            "#10 [12-17 10:00] 用户1: 第一段长消息内容",
            "#20 [12-17 10:01] 用户2: 第二段长消息内容",
        ]
        result = await llm.analyze(
            entries, "群聊", 2, 2, images=[(10, "data:image/jpeg;base64,AAA"), (20, "data:image/jpeg;base64,BBB")],
        )
        assert result.summary == "汇总"
        # Two chunk note calls + one final merge call.
        assert len(seen_inputs) == 3
        chunk1_parts, chunk2_parts, final_input = seen_inputs
        assert chunk1_parts[0]["content"][1]["text"] == "消息 #10 的图片："
        assert chunk1_parts[0]["content"][2]["image_url"] == "data:image/jpeg;base64,AAA"
        assert len(chunk1_parts[0]["content"]) == 3
        assert chunk2_parts[0]["content"][1]["text"] == "消息 #20 的图片："
        assert chunk2_parts[0]["content"][2]["image_url"] == "data:image/jpeg;base64,BBB"
        assert len(chunk2_parts[0]["content"]) == 3
        # Final merge sees distilled text notes only (plain string).
        assert isinstance(final_input, str) and "分段笔记" in final_input

    asyncio.run(run())


def test_chat_image_telegram_download_error_handled_gracefully(chat):
    async def run():
        chat.results["getFile"] = BadRequest("file not found")
        async with chat.app:
            await chat.send(None, photo=photo("missing"), caption="看看")
            assert not chat.create.await_count
            assert "下载图片" in chat.sent[-1]["text"]

    asyncio.run(run())
