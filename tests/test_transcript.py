from zoneinfo import ZoneInfo

from huginn.transcript import ChatLine, build_entries, chunk_entries

TZ = ZoneInfo("Asia/Shanghai")


def test_aliases_and_format():
    lines = [
        ChatLine(1, 1765700000, "111", None, "VPN 连不上"),
        ChatLine(2, 1765700060, "42", 1, "版本号多少？"),
        ChatLine(3, 1765700120, "111", 2, "0.2.0\n鸿蒙 6"),
        ChatLine(4, 1765700180, "222", None, "我也是 8.8.8.8"),
    ]
    entries, speakers = build_entries(lines, TZ, owner_key="42")
    assert speakers == 3
    assert entries[0].startswith("#1 [") and "用户1: VPN 连不上" in entries[0]
    assert "维护者 回复#1: 版本号多少？" in entries[1]
    assert entries[2].endswith("用户1 回复#2: 0.2.0\n    鸿蒙 6")
    assert "用户2:" in entries[3] and "8.8.8.8" not in entries[3]


def test_chunks_respect_limit_and_order():
    entries = [f"#{i} " + "x" * 30 for i in range(10)]
    chunks = chunk_entries(entries, 100)
    assert all(len(c) <= 100 for c in chunks)
    assert "\n".join(chunks) == "\n".join(entries)


def test_oversized_entry_is_truncated():
    chunks = chunk_entries(["y" * 500], 100)
    assert len(chunks) == 1 and len(chunks[0]) <= 100
