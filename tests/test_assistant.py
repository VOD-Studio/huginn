"""Exercise the assistant features through the actual Telegram command dispatcher."""

import asyncio

import pytest

from huginn.memory import Memory
from huginn.store import Store

GUEST = 123456789


def test_memory_persists_replaces_and_rejects_credentials(tmp_path):
    path = tmp_path / "user.db"
    store = Store(path)
    try:
        memory = Memory(store)
        memory.save(1, "设备 Mate 60")
        memory.save(1, "设备 Mate 70")
        memory.save(1, "系统 HarmonyOS 6")
        memory.save(1, "配置 规则模式")
        for unsafe in ("https://example.com/abc", "192.168.2.1", "password=abcdef", "abc@example.com", "多行\n记录"):
            memory.save(1, "配置 " + unsafe)
    finally:
        store.close()
    store = Store(path)
    try:
        memory = Memory(store)
        assert set(memory.context(1).splitlines()) == {"设备：Mate 70", "系统：HarmonyOS 6", "配置：规则模式"}
        assert not memory.context(2)
    finally:
        store.close()


@pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
def test_memory_private_only_survives_new_and_forgets_prior_turns(chat):
    async def run():
        async with chat.app:
            await chat.send("/remember 设备 Mate 70", user=GUEST)
            await chat.send("/memory", user=GUEST)
            assert "Mate 70" in chat.sent[-1]["text"]
            await chat.click(user=GUEST)
            await chat.send("偏好 简洁回答", user=GUEST, reply=chat.messages[-1]["message_id"])
            await chat.send("/new", user=GUEST)
            chat.create.return_value.output_text = "Mate 70 建议"
            await chat.send("适合哪种模式？", user=GUEST)
            payload = str(chat.create.await_args.kwargs["input"])
            assert "Mate 70" in payload and "简洁回答" in payload
            chat.create.return_value.output_text = "普通回答"
            await chat.send("/chat 适合哪种模式？", -100, user=GUEST)
            assert "Mate 70" not in str(chat.create.await_args.kwargs)
            await chat.send("适合哪种模式？")
            assert "Mate 70" not in str(chat.create.await_args.kwargs)
            await chat.send("/forget 设备", user=GUEST)
            await chat.send("再问一次", user=GUEST)
            payload = str(chat.create.await_args.kwargs["input"])
            assert "Mate 70" not in payload and "简洁回答" in payload
            await chat.send("/forget all", user=GUEST)
            await chat.send("/memory", user=GUEST)
            assert "简洁回答" not in chat.sent[-1]["text"]
            chat.create.assert_awaited()
    asyncio.run(run())


def test_yaml_private_upload_group_opt_in_and_no_log_fallback(chat):
    async def run():
        async with chat.app:
            doc = {"file_id": "profile", "file_unique_id": "abc", "file_name": "clash.YML", "mime_type": "text/plain"}
            chat.results["test.jpg"] = b"mixed-port: 99999\nsecret: never-leak-this\n"
            await chat.send(None, document=doc)
            assert chat.calls["getFile"] and chat.sent and "never-leak-this" not in str(chat.sent)
            first = len(chat.calls["getFile"])
            await chat.send(None, -101, document=doc)
            await chat.send(None, -101, document=doc, caption="/check@OtherBot")
            assert len(chat.calls["getFile"]) == first
            await chat.send(None, -101, topic=7, document=doc, caption="/check")
            assert len(chat.calls["getFile"]) == first + 1
            assert chat.sent[-1]["message_thread_id"] == 7
            reply = {"message_id": 17, "date": 50, "chat": {"id": 42, "type": "private"}, "document": doc}
            await chat.send("/log", reply_to_message=reply)
            assert "/check" in chat.sent[-1]["text"]
            await chat.send("/check", reply_to_message=reply)
            assert len(chat.calls["getFile"]) == first + 2
            assert "never-leak-this" not in str(chat.sent)
            chat.create.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("chat", [str(GUEST)], indirect=True)
def test_admin_reports_not_exposed_to_guests_or_groups(chat):
    async def run():
        async with chat.app:
            await chat.send("/daily on", user=GUEST)
            await chat.send("/changelog", -15)
            await chat.send("/daily", -15)
            assert not chat.sent
            await chat.send("/panel", user=GUEST)
            panel = chat.messages[-1]
            assert "项目简报" not in str(panel)
            for action in ("ui:daily:on", "ui:changelog"):
                await chat.click(panel, user=GUEST, data=action)
                assert chat.calls["answerCallbackQuery"][-1].parameters["show_alert"]
            assert not chat.create.await_count and chat.messages[-1] is panel
            await chat.send("/download", user=GUEST)
            assert "GitHub" in chat.sent[-1]["text"]
    asyncio.run(run())
