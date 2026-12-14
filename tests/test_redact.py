import pytest

from huginn.redact import redact


@pytest.mark.parametrize(
    "text,hidden",
    [
        ("订阅 https://example.com/api/v1/client/subscribe?token=abc123", "abc123"),
        ("vmess://eyJhZGQiOiIxLjIuMy40In0=", "eyJhZGQ"),
        ("节点 trojan://pass@host.example:443#hk", "pass@host"),
        ("服务器 8.8.8.8 连不上", "8.8.8.8"),
        ("secret: hunter2", "hunter2"),
        ('"password": "p4ss"', "p4ss"),
        ("uuid 3f2b1c4d-1234-4abc-9def-0123456789ab", "3f2b1c4d"),
        ("邮箱 someone@example.com", "someone@example.com"),
        ("电话 13812345678", "13812345678"),
        ("key sk-proj-abcdefghijklmnopqrstuvwxyz0123", "sk-proj"),
        ("找 @some_user 问问", "some_user"),
    ],
)
def test_hides(text, hidden):
    assert hidden not in redact(text)


@pytest.mark.parametrize(
    "text",
    [
        "TUN 地址 198.18.0.1，网关 172.19.0.1，局域网 192.168.1.1，本地 127.0.0.1",
        "ArkClash 0.2.0 在 HarmonyOS 6.0.0 上",
        "见 https://github.com/VOD-Studio/ArkClash/issues/12",
        "@Component struct Index { @State count: number = 0 }",
        "日志 [ClashVpnAbility] start failed: code=2300028",
    ],
)
def test_keeps_useful_text(text):
    assert redact(text) == text
