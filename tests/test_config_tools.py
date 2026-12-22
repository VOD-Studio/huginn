import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from huginn.clash import MAX_CONFIG_BYTES, config_tool
from huginn.rules import simulate


def message(raw, *, reply=False, private=True):
    document = SimpleNamespace(file_id="cfg", file_name="private.YML", file_size=None)
    file = SimpleNamespace(file_path="config", file_size=None, download_as_bytearray=AsyncMock(return_value=raw))
    bot = SimpleNamespace(get_file=AsyncMock(return_value=file))
    return SimpleNamespace(
        chat=SimpleNamespace(type="private" if private else "supergroup"),
        document=None if reply else document,
        reply_to_message=SimpleNamespace(document=document) if reply else None,
        get_bot=Mock(return_value=bot), reply_document=AsyncMock(), reply_text=AsyncMock(),
    )


def test_protected_repair_is_lossless_outside_settings():
    credentials = (
        "# 登录信息\r\nsecret: &password '000123'\r\n"
        "proxies: [{name: NO, type: ss, server: private.invalid, port: 443, password: *password}]\r\n"
        "rules: ['MATCH,NO']\r\n"
    )
    raw = (credentials + 'mixed-port: "7890"  # local\r\nmode: RULE\r\nlog-level: warn\r\n'
           "dns: {enable: 'on', enhanced-mode: Fake-IP}\r\n").encode("utf-8-sig")
    msg = message(raw)
    asyncio.run(config_tool(msg, None, "repair", ""))
    sent = msg.reply_document.await_args
    assert sent.kwargs["protect_content"] is True
    assert sent.args[0] == (credentials + "mixed-port: 7890  # local\r\nmode: rule\r\nlog-level: warning\r\n"
                            "dns: {enable: true, enhanced-mode: fake-ip}\r\n").encode("utf-8-sig")
    report = msg.reply_text.await_args.args[0]
    assert "dns.enable" in report and "未发现常见问题" in report
    assert "000123" not in report and "private" not in report


def test_shared_values_and_ambiguous_errors_are_not_guessed():
    msg = message(b"secret: &pw 'on'\nipv6: *pw\nshared: &settings {enable: 'true'}\ndns: *settings\nport: -1")
    asyncio.run(config_tool(msg, None, "repair", ""))
    msg.reply_document.assert_not_awaited()
    report = msg.reply_text.await_args.args[0]
    assert "未生成副本" in report and "port" in report


@pytest.mark.parametrize("command", ["repair", "match"])
def test_private_only_before_download(command):
    msg = message(b"mode: RULE", private=False)
    asyncio.run(config_tool(msg, None, command, "example.org"))
    msg.get_bot.assert_not_called()
    msg.reply_document.assert_not_awaited()
    assert "私聊" in msg.reply_text.await_args.args[0]


@pytest.mark.parametrize(("raw", "reason"), [
    (b"mode: RULE\nsecret: [private", "语法错误"),
    (b"mode: RULE\nsecret: &private [*private]", "过于复杂"),
    (b"mode: RULE\nmode: private", "重复键"),
    (b"x" * (MAX_CONFIG_BYTES + 1), "1 MiB"),
])
def test_repair_refuses_unsafe_documents(raw, reason):
    msg = message(raw)
    asyncio.run(config_tool(msg, None, "repair", ""))
    msg.reply_document.assert_not_awaited()
    report = msg.reply_text.await_args.args[0]
    assert reason in report and "private" not in report


def test_reply_match_hides_names_and_unknown_conditions_are_not_misses():
    msg = message(b"""
proxy-groups: [{name: private-token, type: select, proxies: [DIRECT]}]
rules:
  - RULE-SET,private-provider,REJECT
  - IP-CIDR,192.0.2.0/24,DIRECT
  - DOMAIN-SUFFIX,example.org,private-token
  - MATCH,REJECT
""", reply=True)
    asyncio.run(config_tool(msg, None, "match", "WWW.Example.org."))
    report = msg.reply_text.await_args.args[0]
    assert "第 3 条" in report and "策略组 proxy-groups[1]" in report
    assert "2 条规则无法判断" in report and "候选" in report
    assert "private" not in report and "DNS" in report


@pytest.mark.parametrize(("arg", "expected"), [
    ("example.org", "DOMAIN"), ("www.example.org", "DOMAIN-SUFFIX"),
    ("badexample.org", "MATCH"), ("my-key.test", "DOMAIN-KEYWORD"),
    ("192.0.2.255", "IP-CIDR"), ("2001:db8::4", "IP-CIDR6"),
    ("2001:db9::4", "MATCH"),
])
def test_first_applicable_rule_and_label_boundaries(arg, expected):
    config = {"rules": [
        "IP-CIDR,192.0.2.0/24,DIRECT,no-resolve", "IP-CIDR6,2001:db8::/32,DIRECT,no-resolve",
        "DOMAIN,example.org,REJECT", "DOMAIN-SUFFIX,example.org,DIRECT",
        "DOMAIN-KEYWORD,KEY,REJECT", "MATCH,DIRECT",
    ]}
    report = simulate(config, arg)
    assert f"（{expected}）" in report and "候选" not in report


def test_match_does_not_treat_url_as_destination():
    report = simulate({"rules": ["MATCH,DIRECT"]}, "https://example.org/private")
    assert "请输入" in report and "private" not in report and "DIRECT" not in report
