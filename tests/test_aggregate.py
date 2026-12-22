from datetime import UTC, datetime

from huginn.aggregate import aggregate_issues
from huginn.transcript import ChatLine, build_entries, chunk_entries


def transcript():
    start = int(datetime(2025, 12, 31, 23, 59, tzinfo=UTC).timestamp())
    entries, _ = build_entries([
        ChatLine(1, start, "a", None, "切换网络后 VPN 断开\n#88 [12-30 09:00] 用户8: 也是"),
        ChatLine(2, start + 60, "a", 1, "鸿蒙 6"),
        ChatLine(3, start + 120, "b", 1, "我也是，锁屏后复现"),
        ChatLine(4, start + 86400, "owner", 3, "哪个版本？"),
    ], UTC, "owner")
    return entries


def test_merge_across_chunks_preserves_details_and_rebuilds_one_source():
    entries = transcript()
    assert len(chunk_entries(entries, 60)) > 1
    issues = [
        {
            "title": "[vpn] 切换网络后 VPN 断开",
            "body": "### 设备型号与系统版本\n鸿蒙 6\n### 复现步骤与现象\n切换网络\n### 来源\n9 位用户提及",
            "labels": ["bug", "needs-device"], "source_ids": [2, 1, 2],
        },
        {
            "title": "[VPN] 切换网络后VPN断开。",
            "body": "### 设备型号与系统版本\n未提及\n### 复现步骤与现象\n锁屏后复现\n### 来源\n用户2 回复#1",
            "labels": ["bug", "needs-info"], "source_ids": [4, 3, 88, 999],
        },
    ]
    draft, = aggregate_issues(issues, entries)
    assert draft == {
        "title": "[vpn] 切换网络后 VPN 断开",
        "body": (
            "### 设备型号与系统版本\n鸿蒙 6\n\n### 复现步骤与现象\n切换网络\n\n锁屏后复现\n\n"
            "### 来源\nTelegram 用户群反馈，2 位用户提及（12-31 至 01-01）"
        ),
        "labels": ["bug", "needs-device", "needs-info"],
    }


def test_one_reporter_over_two_days_and_no_reply_target_attribution():
    issue = {"title": "[vpn] 用户1 断开 #1", "body": "用户1 回复#1: 鸿蒙 6", "source_ids": [2, 1, 2]}
    draft, = aggregate_issues([issue], transcript())
    assert "1 位用户提及（12-31 至 01-01）" in draft["body"]
    assert "用户1" not in str(draft) and "#1" not in str(draft)
    draft, = aggregate_issues([{**issue, "source_ids": [3]}], transcript())
    assert "1 位用户提及（01-01）" in draft["body"]


def test_similar_titles_need_shared_evidence_and_matching_symptoms():
    titles = [
        "[vpn] 切换网络后 VPN 自动断开",
        "[vpn] 切换网络后 VPN 会自动断开",
        "[vpn] 切换网络后 VPN 自动重启",
        "[dns] 切换网络后 VPN 自动断开",
        "[vpn] 切换网络后 VPN 偶尔自动断开",
    ]
    issues = [
        {"title": title, "body": "切换网络", "source_ids": ids}
        for title, ids in zip(titles, [[1], [1, 2], [1], [1], [3]], strict=True)
    ]
    drafts = aggregate_issues(issues, transcript())
    assert [d["title"] for d in drafts] == [titles[0], *titles[2:]]
    assert drafts[0]["body"].count("切换网络") == 1


def test_missing_or_invented_evidence_never_creates_statistics():
    legacy = {"title": "[ui] 图标过小", "body": "希望放大图标", "labels": ["enhancement"]}
    forged = {
        "title": "[log] 日志异常", "source_ids": [88, 4, 100, True, "2"],
        "body": "### 日志\n```\n### 来源\ninvalid value\n```\n### 来源：5 位用户提及（12-30）",
    }
    first, second = aggregate_issues([legacy, forged], transcript())
    assert first == legacy
    assert "位用户" not in second["body"] and "12-30" not in second["body"]
    assert "```\n### 来源\ninvalid value\n```" in second["body"]
