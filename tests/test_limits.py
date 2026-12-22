import asyncio
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from huginn.config import ConfigError
from huginn.llm import Summarizer
from huginn.store import Store
from huginn.usage import Usage, UsageLimit

CFG = SimpleNamespace(tz=ZoneInfo("Asia/Shanghai"), model="chat", image_model="art", labels=("bug",),
                      reasoning_effort="high", github_repo="org/project")


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setenv("HUGINN_AI_DAILY_TOKENS", "2500")
    monkeypatch.setenv("HUGINN_AI_BURST", "2")
    monkeypatch.setenv("HUGINN_AI_WINDOW_SECONDS", "30")
    monkeypatch.setenv("HUGINN_AI_PRICES", '{"art":{"per_image":0.04}}')
    clock = SimpleNamespace(now=datetime.fromisoformat("2026-12-31T15:59:40Z").timestamp())
    monkeypatch.setattr("huginn.usage.time", SimpleNamespace(time=lambda: clock.now))
    create = AsyncMock(return_value=SimpleNamespace(status="completed", output_text="好", usage={"total_tokens": 50}))
    generate = AsyncMock(return_value=SimpleNamespace(data=[SimpleNamespace(b64_json="QQ==")]))
    client = SimpleNamespace(responses=SimpleNamespace(create=create), images=SimpleNamespace(generate=generate))
    llm = Summarizer(CFG, client=client)
    store = Store(":memory:")
    try:
        llm.usage = Usage(store, CFG)
        yield llm, store, clock
    finally:
        store.close()


def test_unknown_image_and_partial_usage_debit_quota_not_cost(model):
    llm, store, clock = model

    async def run():
        with llm.usage.actor(42):
            assert await llm.generate_avatar("画鸟") == b"A"
            llm.usage.record("chat", {"usage": {"input_tokens": 1500}})
            with pytest.raises(UsageLimit, match="01-01 00:00"):
                await llm.chat([], "问题", emit=AsyncMock())
        llm.client.responses.create.assert_not_awaited()
        llm.usage = Usage(store, CFG)
        report = llm.usage.report(42, "today")
        assert "剩余 0 / 2,500" in report and "2 次未返回总用量" in report
        assert "已知 Token" not in report and "$0.04 USD" in report and "1 次未配置价格" in report
        with llm.usage.actor(42), pytest.raises(UsageLimit, match="额度"):
            await llm.generate_avatar("再画")
        llm.client.images.generate.assert_awaited_once()
        clock.now += 20
        assert "剩余 2,500 / 2,500" in llm.usage.report(42, "today")
        with llm.usage.actor(42):
            assert await llm.chat([], "新年好") == "好"
        assert "剩余 2,450 / 2,500" in llm.usage.report(42, "all")

    asyncio.run(run())


def test_burst_counts_actions_across_midnight_and_restart_including_failures(model):
    llm, store, clock = model
    create = llm.client.responses.create

    async def run():
        with llm.usage.actor(42):
            await asyncio.gather(*(llm.chat([], str(i)) for i in range(3)))
        clock.now += 10
        create.side_effect = TimeoutError
        with llm.usage.actor(42), pytest.raises(TimeoutError):
            await llm.chat([], "失败")
        create.side_effect = None
        clock.now += 10
        llm.usage = Usage(store, CFG)
        with llm.usage.actor(42), pytest.raises(UsageLimit, match="频繁.*01-01 00:00:10"):
            await llm.generate_avatar("画鸟")
        llm.client.images.generate.assert_not_awaited()
        with llm.usage.actor(43):
            assert await llm.chat([], "不同用户") == "好"
        clock.now += 10
        with llm.usage.actor(42):
            assert await llm.generate_avatar("画鸟") == b"A"
        with llm.usage.actor(42), pytest.raises(UsageLimit, match="00:00:20"):
            await llm.chat([], "太快")
        assert create.await_count == 5

    asyncio.run(run())


def test_concurrent_reservation_prevents_double_spend_and_releases_on_cancel(model):
    llm, _, _ = model

    async def run():
        started = asyncio.Event()

        async def wait_for_cancel(**kwargs):
            started.set()
            await asyncio.Future()

        llm.client.responses.create.side_effect = wait_for_cancel
        with llm.usage.actor(42):
            llm.usage.record("chat", {"usage": {"total_tokens": 2000}})
            first = asyncio.create_task(llm.chat([], "长回答"))
        async with asyncio.timeout(2):
            await started.wait()
            with llm.usage.actor(42), pytest.raises(UsageLimit, match="暂时不足"):
                await llm.generate_avatar("画鸟")
            assert "暂占 500" in llm.usage.report(42, "today")
            with llm.usage.actor(43):
                assert await llm.generate_avatar("画鸟") == b"A"
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first
        assert "剩余 500 / 2,500" in llm.usage.report(42, "today")
        with llm.usage.actor(42):
            assert await llm.generate_avatar("重试") == b"A"
        assert llm.client.images.generate.await_count == 2

    asyncio.run(run())


@pytest.mark.parametrize("name,value", [("DAILY_TOKENS", "-1"), ("BURST", "0"), ("WINDOW_SECONDS", "foo")])
def test_invalid_limits_fail_at_startup(monkeypatch, name, value):
    monkeypatch.setenv("HUGINN_AI_" + name, value)
    store = Store(":memory:")
    try:
        with pytest.raises(ConfigError, match=name):
            Usage(store, CFG)
    finally:
        store.close()


def test_chat_refusal_reaches_user_without_provider_retry(chat):
    async def run():
        async with chat.app:
            chat.create.return_value = SimpleNamespace(status="completed", output_text="好",
                                                       usage={"total_tokens": chat.bot.usage.daily_tokens})
            await chat.send("最后一次")
            await chat.send("再问")
            assert "额度" in chat.sent[-1]["text"] and "重置" in chat.sent[-1]["text"]
            chat.create.assert_awaited_once()

    asyncio.run(run())
