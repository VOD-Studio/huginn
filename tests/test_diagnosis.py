"""Exercise diagnostic branching, privacy and ownership through Telegram updates."""

import asyncio
from unittest.mock import AsyncMock, Mock

import pytest


def test_private_evidence_and_redacted_draft(chat):
    async def run():
        async with chat.app:
            chat.bot.memory.save(42, "设备 Mate 70")
            chat.bot.knowledge.search = Mock(return_value=[{"text": "导入失败时查看解析错误"}])
            chat.bot.create_issue_draft = AsyncMock()
            await chat.send("/diagnose")
            start = chat.messages[-1]
            chat.create.assert_not_called()
            chat.create.return_value.output_text = '{"check":"parse"}'
            await chat.send("导入失败 https://example.org/private\n密码：私密口令", reply=start["message_id"])
            step = chat.messages[-1]
            assert "缩进" in step["text"] and step["text"].count("？") == 1
            request = chat.create.await_args.kwargs
            assert "Mate 70" in request["input"] and "导入失败时查看解析错误" in request["input"]
            assert "example.org" not in str(chat.bot.knowledge.search.call_args)
            assert "私密口令" not in request["input"]
            chat.create.return_value.output_text = '{"check":"version"}'
            mid = await chat.send("缺少引用对象\nAuthorization: Bearer secret_value", reply=step["message_id"])
            latest = chat.messages[-1]
            assert "版本号" in latest["text"]
            assert "缺少引用对象" in chat.create.await_args.kwargs["input"]
            assert "secret_value" not in chat.create.await_args.kwargs["input"]
            await chat.click(step, data="diag:draft")
            chat.bot.create_issue_draft.assert_not_awaited()
            await chat.click(latest, data="diag:draft")
            await chat.click(latest, data="diag:draft")
            chat.bot.create_issue_draft.assert_awaited_once()
            call = chat.bot.create_issue_draft.await_args
            msg, material = call.args
            assert msg.from_user.id == 42 and msg.message_id == mid and not call.kwargs["include_reply"]
            assert "导入失败" in material and "缩进" in material and "缺少引用对象" in material
            for value in ("Mate 70", "example.org", "私密口令", "secret_value", "导入失败时查看解析错误"):
                assert value not in material
    asyncio.run(run())


@pytest.mark.parametrize("chat", ["80"], indirect=True)
def test_topic_owner_and_stale_prompts(chat):
    async def run():
        async with chat.app:
            chat.bot.memory.context = Mock(side_effect=AssertionError("private memory in group"))
            chat.bot.create_issue_draft = AsyncMock()
            chat.create.return_value.output_text = '{"check":"vpn"}'
            await chat.send("/diagnose 无法联网", -10, topic=12)
            network = chat.messages[-1]
            await chat.send("/diagnose 锁屏断开", -10, topic=13)
            screen = chat.messages[-1]
            await chat.click(network, user=80, data="diag:draft")
            await chat.click({**network, "message_thread_id": 13}, data="diag:draft")
            chat.bot.create_issue_draft.assert_not_awaited()
            await chat.send("其他人的回答", -10, user=80, topic=12, reply_to_message=network)
            await chat.send("错误话题", -10, topic=13, reply_to_message=network)
            assert chat.create.await_count == 2
            chat.create.return_value.output_text = '{"check":"node"}'
            await chat.send("已连接", -10, topic=12, reply=network["message_id"])
            current = chat.messages[-1]
            assert current["message_thread_id"] == 12 and "延迟" in current["text"]
            assert "锁屏断开" not in chat.create.await_args.kwargs["input"]
            await chat.click(screen, data="diag:solved")
            await chat.click(screen, data="diag:draft")
            await chat.send("旧回复", -10, topic=12, reply_to_message=network)
            assert chat.create.await_count == 3
            await chat.click(current, data="diag:draft")
            chat.bot.create_issue_draft.assert_awaited_once()
            msg, material = chat.bot.create_issue_draft.await_args.args
            assert msg.message_thread_id == 12 and msg.from_user.id == 42
            assert "已连接" in material and "锁屏断开" not in material and "其他人的回答" not in material
            chat.bot.memory.context.assert_not_called()
    asyncio.run(run())


def test_failed_model_offline_branch_stop_and_clear(chat):
    async def run():
        async with chat.app:
            chat.bot.create_issue_draft = AsyncMock()
            chat.create.side_effect = RuntimeError("private backend details")
            await chat.send("/diagnose 打开就闪退")
            first = chat.messages[-1]
            assert "闪退前" in first["text"] and "backend" not in first["text"]
            chat.create.side_effect = None
            chat.create.return_value.output_text = '{"check":"发送密码和节点地址"}'
            await chat.send("打开应用时", reply=first["message_id"])
            second = chat.messages[-1]
            assert "更新" in second["text"] and "发送密码" not in second["text"]
            await chat.click(second, data="diag:stop")
            await chat.click(second, data="diag:draft")
            await chat.send("/diagnose 超时")
            current = chat.messages[-1]
            assert "延迟" in current["text"]
            chat.bot.diagnosis.clear(42)
            await chat.click(current, data="diag:draft")
            chat.bot.create_issue_draft.assert_not_awaited()
    asyncio.run(run())
