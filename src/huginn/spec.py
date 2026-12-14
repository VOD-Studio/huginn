"""Parsing the range argument of /s."""

from __future__ import annotations

import re
from dataclasses import dataclass

USAGE = "看不懂这个范围。用法：/s（最近若干条）、/s 300、/s 30m、/s 6h、/s 2d"

_UNITS = {"m": (60, "分钟"), "h": (3600, "小时"), "d": (86400, "天")}


class SpecError(ValueError):
    pass


@dataclass(frozen=True)
class Range:
    count: int
    label: str
    since: int | None = None
    from_message_id: int | None = None


def parse_range(arg: str, *, default_count: int, max_count: int, now: int) -> Range:
    arg = arg.strip().lower()
    if not arg:
        return Range(count=default_count, label=f"最近 {default_count} 条")
    if arg.isdigit():
        n = int(arg)
        if n <= 0:
            raise SpecError(USAGE)
        n = min(n, max_count)
        return Range(count=n, label=f"最近 {n} 条")
    match = re.fullmatch(r"(\d+)\s*([mhd])", arg)
    if match:
        amount = int(match.group(1))
        seconds, unit = _UNITS[match.group(2)]
        if amount <= 0:
            raise SpecError(USAGE)
        return Range(count=max_count, label=f"最近 {amount} {unit}", since=now - amount * seconds)
    raise SpecError(USAGE)
