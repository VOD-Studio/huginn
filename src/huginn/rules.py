"""Offline destination-only simulation. Never echo arbitrary configuration values."""

import re
from ipaddress import ip_address, ip_network

_BUILTINS = {"DIRECT", "REJECT", "REJECT-DROP", "PASS", "COMPATIBLE", "GLOBAL", "REJECT-TINYGIF"}
_DOMAIN = {"DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD"}
_CIDR = {"IP-CIDR", "IP-CIDR6"}
_FINAL = {"MATCH", "FINAL"}
_NOTE = "仅按规则模式离线模拟，不查询 DNS、不加载外部规则或地理库，不判断进程、端口和实际选中节点。"


def _domain(value: str) -> str | None:
    if not value or len(value) > 254:
        return None
    try:
        name = value.encode("idna").decode("ascii").lower().removesuffix(".")
    except UnicodeError:
        return None
    if len(name) > 253 or re.fullmatch(r"[0-9.]+", name):
        return None
    if all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", part) for part in name.split(".")):
        return name
    return None


def _target(config: dict, name: str) -> str:
    if name in _BUILTINS:
        return name
    # A name itself can be an alias for a password, URL or token. Report a stable locator instead.
    for key, label in (("proxy-groups", "策略组"), ("proxies", "节点")):
        items = config.get(key)
        if isinstance(items, list):
            for i, obj in enumerate(items, 1):
                if isinstance(obj, dict) and obj.get("name") == name:
                    return f"{label} {key}[{i}]"
    return "未找到对应的策略组或节点"


def _matches(kind, value, host, address, no_resolve) -> bool | None:
    if kind in _DOMAIN:
        if address is not None:
            return False
        if kind == "DOMAIN-KEYWORD":
            return value.lower() in host
        domain = _domain(value)
        if domain is None:
            return None
        return host == domain or (kind == "DOMAIN-SUFFIX" and host.endswith("." + domain))
    if kind in _CIDR:
        if address is None:
            return False if no_resolve else None
        try:
            return address in ip_network(value, strict=False)
        except ValueError:
            return None
    return None


def simulate(config: dict, arg: str) -> str:
    arg = arg.strip()
    try:
        if "%" in arg:
            raise ValueError
        address = ip_address(arg)
        host = None
    except ValueError:
        address = None
        host = _domain(arg)
        if host is None:
            return "请输入单个域名或 IP 地址，例如 /match example.org，不要包含协议、端口或路径。"

    rules = config.get("rules")
    if not isinstance(rules, list) or not rules:
        return "未找到非空的 rules 列表。"
    unknown = 0
    result = "没有命中可判断的规则。"
    for i, rule in enumerate(rules, 1):
        fields = [s.strip() for s in rule.split(",", 4)] if isinstance(rule, str) else []
        if not fields or not all(fields):
            unknown += 1
            continue
        kind = fields[0].upper()
        if kind in _FINAL and len(fields) == 2:
            matched = True
        elif len(fields) == 3 or (len(fields) == 4 and fields[-1].lower() == "no-resolve"):
            matched = _matches(kind, fields[1], host, address, len(fields) == 4)
        else:
            matched = None
        if matched:
            target = _target(config, fields[1] if kind in _FINAL else fields[2])
            result = f"{'候选' if unknown else '命中'}：第 {i} 条规则（{kind}）→ {target}"
            break
        if matched is None:
            unknown += 1
    if unknown:
        result += f"\n有 {unknown} 条规则无法判断，可能优先命中，结果不确定。"
    mode = config.get("mode", "rule")
    if not isinstance(mode, str) or mode.lower() != "rule":
        result += "\n配置并非规则模式，实际路由可能绕过 rules。"
    return result + "\n" + _NOTE
