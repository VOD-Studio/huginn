import asyncio
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from huginn.config import ConfigError
from huginn.store import Store
from huginn.usage import Usage

CFG = SimpleNamespace(tz=ZoneInfo("Asia/Shanghai"))


@pytest.fixture
def meter(monkeypatch):
    monkeypatch.setenv("HUGINN_AI_PRICES", '''{
        "chat": {"input": 2, "cached": 0.2, "output": 8},
        "art": {"input": 3, "output": 6, "per_image": 0.04}
    }''')
    store = Store(":memory:")
    try:
        yield Usage(store, CFG)
    finally:
        store.close()


def test_cached_input_and_multiple_images_survive_repricing(tmp_path, monkeypatch):
    path = tmp_path / "usage.db"
    monkeypatch.setenv("HUGINN_AI_PRICES", '{"chat":{"input":2,"cached":0.2,"output":8},"art":{"per_image":0.04}}')
    store = Store(path)
    try:
        usage = Usage(store, CFG)
        with usage.actor(73):
            usage.record("chat", SimpleNamespace(usage=SimpleNamespace(
                input_tokens=1000, input_tokens_details=SimpleNamespace(cached_tokens=200),
                output_tokens=50, output_tokens_details=SimpleNamespace(reasoning_tokens=35),
            )))
            usage.record("art", SimpleNamespace(data=[object(), object()]), image=True)
    finally:
        store.close()
    monkeypatch.delenv("HUGINN_AI_PRICES")
    store = Store(path)
    try:
        text = Usage(store, CFG).report(73, "all")
        assert "生成图片 2 张" in text and "1 次未返回完整 Token 用量" in text
        assert "Token 1,050" in text and "输入 1,000（含缓存 200）" in text
        assert "$0.08204 USD" in text
    finally:
        store.close()


def test_image_rates_override_tokens_only_for_images(meter):
    response = {"data": [{}], "usage": {"input_tokens": 100, "output_tokens": 200,
                                        "input_tokens_details": {"cached_tokens": 50}}}
    with meter.actor(42):
        meter.record("art", response, image=True)
        meter.record("art", response)
    text = meter.report(42, "all")
    assert "Token 600" in text and "生成图片 1 张" in text
    assert "$0.0415 USD" in text


def test_unknown_price_and_partial_usage_do_not_become_free_calls(meter):
    with meter.actor(73):
        meter.record("unlisted", {"usage": {"input_tokens": 10, "output_tokens": 15}})
        meter.record("chat", {"usage": {"total_tokens": 70}})
        meter.record("chat", {})
        text = meter.report(73, "all")
        assert "Token 95" in text and "2 次未返回完整 Token 用量" in text
        assert "1 次未配置价格" in text and "2 次缺少计费用量" in text
        assert "$" not in text
        meter.record("chat", {"usage": {"input_tokens": 0, "output_tokens": 0}})
        assert "$0 USD（仅 1 次）" in meter.report(73, "all")


def test_actor_isolation_and_admin_totals(meter):
    async def record(user_id, tokens):
        with meter.actor(user_id):
            await asyncio.sleep(0)
            meter.record("chat", {"usage": {"input_tokens": tokens, "output_tokens": 0}})

    async def run():
        await asyncio.gather(record(41, 7), record(42, 11))

    asyncio.run(run())
    meter.record("art", {"data": [{}]}, image=True)
    mine = meter.report(41, "all")
    assert "Token 7" in mine and "用户 42" not in mine and "生成图片 0 张" in mine
    assert "Token 11" in meter.report(42, "all")
    assert "暂无调用记录" in meter.report(43, "all")
    admin = meter.report(None, "all")
    assert "用户 41" in admin and "用户 42" in admin and "未归属" in admin
    assert "合计\n调用 3 次，生成图片 1 张" in admin and "Token 18" in admin
    assert "$0.040036 USD" in admin


def test_local_midnight_and_month_boundary(meter, monkeypatch):
    clock = SimpleNamespace(time=lambda: instant.timestamp())
    monkeypatch.setattr("huginn.usage.time", clock)
    with meter.actor(42):
        for utc, tokens in [("2025-12-31T15:59:59Z", 100), ("2025-12-31T16:00:00Z", 10),
                            ("2026-01-01T16:00:00Z", 1)]:
            instant = datetime.fromisoformat(utc)
            meter.record("chat", {"usage": {"input_tokens": tokens, "output_tokens": 0}})
    assert "Token 1\n" in meter.report(42, "today")
    assert "Token 11\n" in meter.report(42, "month")
    assert "Token 111\n" in meter.report(42, "all")


@pytest.mark.parametrize("rates", ['{"input":2}', '{"per_image":-1}', '{"per_image":true}', '{"per_image":NaN}'])
def test_reject_invalid_prices(monkeypatch, rates):
    monkeypatch.setenv("HUGINN_AI_PRICES", '{"chat":' + rates + '}')
    store = Store(":memory:")
    try:
        with pytest.raises(ConfigError, match="HUGINN_AI_PRICES"):
            Usage(store, CFG)
    finally:
        store.close()
