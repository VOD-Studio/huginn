import asyncio

import pytest
from telegram.error import BadRequest

from huginn.clash import MAX_CONFIG_BYTES, check_config


def inspect(text):
    return check_config(text.encode())


def test_anchors_provider_and_forward_references():
    report = inspect("""
base: &base {type: ss, server: example.invalid, port: 443}
proxies:
  - {<<: *base, name: NO, port: 8443}
proxy-providers:
  remote: {type: http, url: 'https://example.invalid/secret'}
proxy-groups:
  - {name: main, type: select, proxies: [backup, NO]}
  - {name: backup, type: fallback, use: [remote]}
rule-providers:
  sites: {type: file, behavior: domain, path: ./sites.yaml}
rules:
  - RULE-SET,sites,main
  - IP-CIDR,192.0.2.0/24,DIRECT,no-resolve
  - MATCH,REJECT
""")
    assert "未发现常见问题" in report
    assert "example.invalid" not in report


@pytest.mark.parametrize(("text", "issue"), [
    ("secret: [unclosed", "语法错误"),
    ("secret: !!python/object/apply:os.system ['echo secret']", "不安全标签"),
    ("dns:\n  secret: true\n  secret: false", "第 3 行：重复键"),
    ("secret: &a [*a]", "过于复杂"),
    ("secret: " + "[" * 50 + "]" * 50, "过于复杂"),
    ("secret: &a [x,x,x,x,x,x,x,x,x,x]\nb: &b [" + "*a," * 100 + "]\nc: [" + "*b," * 60 + "]", "过于复杂"),
    ("secret: unexpected", "未识别"),
    ("rules: []\n---\nsecret: value", "语法错误"),
    (r'secret: "\UFFFFFFFF"', "语法错误"),
])
def test_untrusted_yaml_never_echoed(text, issue):
    report = inspect(text)
    assert issue in report
    assert "secret" not in report


def test_bad_values_and_policy_references():
    report = inspect("""
port: 7890
socks-port: 7890
mixed-port: 65536
mode: secret
dns: {enhanced-mode: secret}
proxies: [{name: secret, type: ss, port: 0, dialer-proxy: other}]
proxy-groups:
  - {name: other, type: select, proxies: [secret, missing], use: [unknown]}
  - {name: secret, type: select, proxies: []}
rules:
  - RULE-SET,missing,unknown
  - DOMAIN-SUFFIX,private.invalid,DIRECT
  - DOMAIN-SUFFIX,PRIVATE.invalid,REJECT
  - MATCH,DIRECT
  - IP-CIDR,192.0.2.1/89,REJECT,no-resolve
""")
    for issue in ("端口冲突", "mixed-port", "mode", "dns.enhanced-mode", "节点端口", "名称重复", "空策略组",
                  "循环引用", "proxies[2]", "proxy-providers", "rule-providers", "规则冲突", "兜底", "CIDR"):
        assert issue in report
    for sensitive in ("secret", "unknown", "missing", "private.invalid", "192.0.2"):
        assert sensitive not in report


def test_complicated_rule_and_provider_cycles():
    report = inspect("""
proxy-providers:
  remote: {type: file, path: local.yaml, proxy: chain}
proxy-groups:
  - {name: chain, type: select, use: [remote]}
rules:
  - AND,((NETWORK,UDP),(DST-PORT,443)),chain
  - MATCH,DIRECT
""")
    assert "循环引用" in report and "发现 1 项" in report


def test_malformed_nodes_and_large_reports():
    report = inspect("proxies: [{name: [], type: {}}]\nproxy-groups: false\nrules:\n" + "  - MATCH,secret\n" * 1000)
    assert "应为列表" in report and "未展示" in report
    assert "secret" not in report and len(report) < 4096


def test_private_yaml_download_is_local_only(chat):
    async def run():
        async with chat.app:
            chat.results["test.jpg"] = b"mode: invalid\nsecret: https://private.invalid/password"
            await chat.send(None, document={"file_id": "cfg", "file_unique_id": "unique", "file_name": "secret.YML"})
            text = chat.sent[-1]["text"]
            assert "mode" in text and "private.invalid" not in text and "secret" not in text
            chat.create.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("stage", ["document", "file", "download", "error"])
def test_download_failures_are_bounded_and_private(chat, stage):
    async def run():
        async with chat.app:
            document = {"file_id": "cfg", "file_unique_id": "unique", "file_name": "secret.yaml"}
            if stage == "document":
                document["file_size"] = MAX_CONFIG_BYTES + 1
            elif stage == "file":
                chat.results["getFile"]["file_size"] = MAX_CONFIG_BYTES + 1
            elif stage == "download":
                chat.results["test.jpg"] = b"x" * (MAX_CONFIG_BYTES + 1)
            else:
                chat.results["test.jpg"] = BadRequest("secret")
            await chat.send(None, document=document)
            text = chat.sent[-1]["text"]
            assert ("下载" if stage == "error" else "1 MiB") in text
            assert "secret" not in text
            assert bool(chat.calls["getFile"]) == (stage != "document")
            assert bool(chat.calls["test.jpg"]) == (stage in ("download", "error"))
            chat.create.assert_not_awaited()
    asyncio.run(run())
