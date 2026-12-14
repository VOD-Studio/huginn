"""Masks things that must not reach a public issue (or the model, where avoidable)."""

from __future__ import annotations

import ipaddress
import re

# ArkTS decorators look like Telegram mentions; leave them alone.
_DECORATORS = {
    "component", "componentv2", "entry", "state", "prop", "link", "provide", "consume",
    "objectlink", "observed", "observedv2", "watch", "builder", "builderparam", "styles",
    "extend", "reusable", "concurrent", "sendable", "track", "trace", "local", "param",
    "once", "event", "monitor", "computed", "provider", "consumer", "require", "type",
    "localstorageprop", "localstoragelink", "storageprop", "storagelink", "animatableextend",
}

_IPV4 = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")

_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(?:vmess|vless|ssr?|trojan|hysteria2?|hy2|tuic|anytls|socks5?|wireguard|wg|snell)://\S+", re.I), "[节点链接]"),
    (re.compile(r"https?://(?!(?:www\.)?github\.com/)\S*?(?:sub|token=|key=|passw|uuid=|/api/v1/client)\S*", re.I), "[订阅链接]"),
    (re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"), "[已打码]"),
    (re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"), "[已打码]"),
    (re.compile(r"\b(?:ghp|gho|ghu|ghs|github_pat)_[A-Za-z0-9_]{20,}"), "[已打码]"),
    (re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I), "[UUID]"),
    (re.compile(r"(?i)\b(secret|token|password|passwd|api[-_]?key|uuid)([\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+"), r"\1\2[已打码]"),
    (re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"), "[邮箱]"),
    (re.compile(r"(?<!\d)(?:\+?86[- ]?)?1[3-9]\d{9}(?!\d)"), "[手机号]"),
]

_MENTION = re.compile(r"(?<![\w.@])@([A-Za-z][A-Za-z0-9_]{4,31})\b")


def _ip(match: re.Match[str]) -> str:
    text = match.group(0)
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return text  # e.g. 999.1.1.1 is not an address, likely a version string
    # Private, loopback, fake-ip (198.18/15), CGNAT and similar ranges are useful in bug reports.
    if ip.is_private or ip.is_loopback or ip.is_reserved or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip in ipaddress.ip_network("100.64.0.0/10"):
        return text
    return "[IP]"


def _mention(match: re.Match[str]) -> str:
    return match.group(0) if match.group(1).lower() in _DECORATORS else "[用户名]"


def redact(text: str) -> str:
    for pattern, replacement in _RULES:
        text = pattern.sub(replacement, text)
    text = _IPV4.sub(_ip, text)
    return _MENTION.sub(_mention, text)
