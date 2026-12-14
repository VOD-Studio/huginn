"""Runs the summarizer on a made-up chat to check the model and prompts. Usage: uv run --env-file .env scripts/try_llm.py"""

import asyncio
import time

from huginn.config import Config
from huginn.llm import Summarizer
from huginn.transcript import ChatLine, build_entries

T0 = int(time.time()) - 3600
CHAT = [
    ("1", "更新到 0.2.0 以后 VPN 开不起来了，点连接一直转圈"),
    ("2", "我也是，Mate 60 Pro，HarmonyOS 5.1"),
    ("1", "Pura 70，鸿蒙 6.0，订阅是 https://sub.example.com/api/v1/client/subscribe?token=deadbeef"),
    ("owner", "有日志吗？make log 抓一下"),
    ("1", "[ClashVpnAbility] startVpn failed: code=2300028 tun fd invalid\n[ArkClashCore] dial 8.8.4.4:53 timeout"),
    ("3", "今天天气不错"),
    ("2", "另外能不能加个按延迟自动选节点的功能，手动选太麻烦"),
    ("4", "+1 自动选节点"),
    ("3", "规则订阅更新后要重启才生效，是不是 bug？"),
    ("owner", "规则那个是已知问题，下个版本修了"),
]


async def main():
    cfg = Config.from_env()
    lines = [ChatLine(i + 1, T0 + i * 60, str(cfg.owner_id) if who == "owner" else who, None, text) for i, (who, text) in enumerate(CHAT)]
    entries, speakers = build_entries(lines, cfg.tz, str(cfg.owner_id))
    llm = Summarizer(cfg)
    start = time.monotonic()
    result = await llm.analyze(entries, "测试群聊", len(lines), speakers)
    print(f"--- analyze took {time.monotonic() - start:.1f}s")
    print(result.summary)
    for issue in result.issues:
        print("\n=====", issue.title, issue.labels)
        print(issue.body)
    if result.issues:
        first = result.issues[0]
        start = time.monotonic()
        revised = await llm.revise(result.material, first.title, first.body, first.labels, "标题再短一点，范围用 vpn")
        print(f"\n--- revise took {time.monotonic() - start:.1f}s")
        print("=====", revised.title, revised.labels)
        print(revised.body)


asyncio.run(main())
