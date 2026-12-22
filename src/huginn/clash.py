"""Inspect, simulate and conservatively repair Clash/Mihomo YAML locally."""

import asyncio
import logging
from graphlib import CycleError, TopologicalSorter
from ipaddress import ip_network

import yaml
from telegram import Document, Message
from telegram.error import TelegramError

from .rules import _BUILTINS, simulate

log = logging.getLogger("huginn")
MAX_CONFIG_BYTES = 1024 * 1024
_MAX_DEPTH = 40
_MAX_NODES = 50_000
_MAX_FINDINGS = 20
_TOO_LARGE = "请发送 1 MiB 以内的 Clash/Mihomo YAML 配置。"
_TOO_COMPLEX = "YAML 过于复杂，请减少嵌套、节点或锚点引用后再试。"
_PORTS = ("port", "socks-port", "mixed-port", "redir-port", "tproxy-port")
_GROUP_TYPES = {"select", "url-test", "fallback", "load-balance", "relay", "smart"}
_TAGS = {"tag:yaml.org,2002:" + t for t in ("map", "seq", "str", "int", "float", "bool", "null")}


def _yaml_file(document: Document) -> bool:
    return (document.file_name or "").lower().endswith((".yaml", ".yml"))


def is_config(msg: Message) -> bool:
    return bool(msg.document and not (msg.forward_origin or msg.animation or msg.has_protected_content)
                and _yaml_file(msg.document))


class _InvalidConfig(ValueError):
    """Only fixed, user-facing messages; never include parser diagnostics or values."""


class _Loader(yaml.BaseLoader):
    # Compose only: never construct Python objects or implicitly convert names like NO to bool.
    depth = nodes = 0

    def compose_node(self, parent, index):
        self.depth += 1
        self.nodes += 1
        if self.depth > _MAX_DEPTH or self.nodes > _MAX_NODES:
            raise _InvalidConfig(_TOO_COMPLEX)
        node = super().compose_node(parent, index)
        self.depth -= 1
        if node.tag not in _TAGS:
            raise _InvalidConfig(f"第 {node.start_mark.line + 1} 行：不支持的 YAML 标签，请移除自定义或不安全标签。")
        return node


def _expand(root: yaml.MappingNode) -> dict:
    # Bound the expanded tree separately: a small DAG can reference massive subtrees or strings.
    nodes_left = _MAX_NODES
    chars_left = MAX_CONFIG_BYTES * 4

    def expand(node, depth=1):
        nonlocal nodes_left, chars_left
        nodes_left -= 1
        if depth > _MAX_DEPTH or nodes_left < 0:
            raise _InvalidConfig(_TOO_COMPLEX)
        if isinstance(node, yaml.ScalarNode):
            chars_left -= len(node.value)
            if chars_left < 0:
                raise _InvalidConfig(_TOO_COMPLEX)
            return node.value
        if isinstance(node, yaml.SequenceNode):
            return [expand(item, depth + 1) for item in node.value]
        fields = {}
        defaults = {}
        merged = False
        for key, value in node.value:
            line = key.start_mark.line + 1
            if not isinstance(key, yaml.ScalarNode):
                raise _InvalidConfig(f"第 {line} 行：配置键必须是字符串。")
            name = expand(key, depth + 1)
            merge = name == "<<" and key.style is None
            if (merged if merge else name in fields):
                raise _InvalidConfig(f"第 {line} 行：重复键，请合并同名配置项。")
            data = expand(value, depth + 1)
            if not merge:
                fields[name] = data
                continue
            merged = True
            for item in reversed(data if isinstance(data, list) else [data]):
                if not isinstance(item, dict):
                    raise _InvalidConfig(f"第 {line} 行：合并键必须引用映射或映射列表。")
                defaults.update(item)
        return defaults | fields if merged else fields

    return expand(root)


def _name(value) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _port(value, minimum=1) -> bool:
    return (_name(value) and len(value) <= 5 and value.isascii() and value.isdecimal()
            and minimum <= int(value) <= 65535)


class _Check:
    def __init__(self, config: dict):
        self.config = config
        self.findings = []
        self.total = 0
        self.targets = {}
        self.graph = TopologicalSorter()

    def warn(self, location, text):
        self.total += 1
        if len(self.findings) < _MAX_FINDINGS:
            self.findings.append(f"• {location}：{text}")

    def section(self, obj, key, kind, prefix=""):
        if key in obj:
            if isinstance(obj[key], kind):
                return obj[key]
            self.warn(prefix + key, "应为列表" if kind is list else "应为映射")
        return kind()

    def choice(self, obj, key, options, prefix=""):
        if key in obj and obj[key] not in options:
            self.warn(prefix + key, "应为 " + " / ".join(options))

    def settings(self):
        used = {}
        for key in _PORTS:
            if key not in self.config:
                continue
            value = self.config[key]
            if not _port(value, 0):
                self.warn(key, "监听端口应为 0–65535 的整数，0 表示关闭")
            elif int(value):
                if int(value) in used:
                    self.warn(key, f"与 {used[int(value)]} 端口冲突，请分开设置")
                used[int(value)] = key
        for key in ("mode", "log-level"):
            self.choice(self.config, key, _OPTIONS[key])
        for key in ("allow-lan", "ipv6", "unified-delay", "tcp-concurrent"):
            self.choice(self.config, key, ("true", "false", "True", "False"))
        dns = self.section(self.config, "dns", dict)
        self.choice(dns, "enhanced-mode", _OPTIONS["dns.enhanced-mode"], "dns.")
        self.choice(dns, "enable", ("true", "false", "True", "False"), "dns.")
        self.section(dns, "nameserver", list, "dns.")

    def reference(self, location, value, owner=None):
        if not _name(value) or (value not in self.targets and value not in _BUILTINS):
            self.warn(location, "未找到对应节点或策略组，请检查名称和大小写")
        elif owner and value in self.targets:
            self.graph.add(owner, self.targets[value])

    def providers(self, key):
        providers = self.section(self.config, key, dict)
        for i, (name, obj) in enumerate(providers.items(), 1):
            loc = f"{key}[{i}]"
            if not _name(name) or not isinstance(obj, dict):
                self.warn(loc, "需要非空名称和配置映射")
                continue
            kind = obj.get("type")
            if kind not in ("file", "http", "inline"):
                self.warn(loc, "type 应为 file / http / inline")
            elif kind == "http" and not (_name(obj.get("url")) and obj["url"].startswith(("http://", "https://"))):
                self.warn(loc, "请设置有效的 HTTP(S) url")
            elif kind == "file" and not _name(obj.get("path")):
                self.warn(loc, "缺少本地 path")
            elif kind == "inline" and not isinstance(obj.get("payload"), list):
                self.warn(loc, "inline 需要 payload 列表")
            if key == "rule-providers" and obj.get("behavior") not in ("domain", "ipcidr", "classical"):
                self.warn(loc, "behavior 应为 domain / ipcidr / classical")
            if "proxy" in obj:
                self.reference(loc + ".proxy", obj["proxy"], loc)
            if key == "proxy-providers":
                override = self.section(obj, "override", dict, loc + ".")
                if "dialer-proxy" in override:
                    self.reference(loc + ".override.dialer-proxy", override["dialer-proxy"], loc)
        return {name: f"{key}[{i}]" for i, name in enumerate(providers, 1)}

    def routes(self):
        items = []
        for key in ("proxies", "proxy-groups"):
            for i, obj in enumerate(self.section(self.config, key, list), 1):
                loc = f"{key}[{i}]"
                if not isinstance(obj, dict):
                    self.warn(loc, "应为配置映射")
                    continue
                name = obj.get("name")
                if not _name(name):
                    self.warn(loc, "缺少非空 name")
                elif name in self.targets or name in _BUILTINS:
                    self.warn(loc, "名称重复或占用内置策略名，请重命名")
                else:
                    self.targets[name] = loc
                items.append((loc, obj, key == "proxy-groups"))
        providers = self.providers("proxy-providers")
        for loc, obj, group in items:
            if "dialer-proxy" in obj:
                self.reference(loc + ".dialer-proxy", obj["dialer-proxy"], loc)
            kind = obj.get("type")
            if not group:
                if not _name(kind):
                    self.warn(loc, "缺少节点 type")
                if "port" in obj and not _port(obj["port"]):
                    self.warn(loc, "节点端口应为 1–65535 的整数")
                if kind in ("ss", "ssr", "vmess", "vless", "trojan", "socks5", "http"):
                    if not _name(obj.get("server")) or "port" not in obj:
                        self.warn(loc, "请填写节点 server 和 port")
                continue
            if not _name(kind) or kind not in _GROUP_TYPES:
                self.warn(loc, "请检查策略组 type，例如 select 或 url-test")
            members = self.section(obj, "proxies", list, loc + ".")
            uses = self.section(obj, "use", list, loc + ".")
            if not members and not uses and not any(obj.get(k) in ("true", "True") for k in (
                "include-all", "include-all-proxies", "include-all-providers"
            )):
                self.warn(loc, "空策略组，请配置 proxies、use 或自动包含选项")
            for i, member in enumerate(members, 1):
                self.reference(f"{loc}.proxies[{i}]", member, loc)
            for i, provider in enumerate(uses, 1):
                if not _name(provider) or provider not in providers:
                    self.warn(f"{loc}.use[{i}]", "未找到对应的 proxy-providers 定义")
                else:
                    self.graph.add(loc, providers[provider])

    def rules(self, rules, providers, subrules, owner=None):
        seen = {}
        catch_all = None
        for i, rule in enumerate(rules, 1):
            loc = f"{owner + '.' if owner else ''}rules[{i}]"
            if catch_all:
                self.warn(loc, f"位于第 {catch_all} 条兜底规则之后，不会生效，请将兜底移至末尾")
                catch_all = None
            if not _name(rule):
                self.warn(loc, "应为逗号分隔的规则字符串")
                continue
            fields = [part.strip() for part in rule.split(",")]
            kind = fields[0].upper()
            if fields[-1].lower() == "no-resolve":
                fields.pop()
            final = kind in ("MATCH", "FINAL")
            if len(fields) < (2 if final else 3) or not all(fields) or (final and len(fields) != 2):
                self.warn(loc, "请检查规则类型、匹配条件和目标策略的格式")
                continue
            target = fields[-1]
            value = ",".join(fields[1:-1])
            if final:
                catch_all = i
                kind = "MATCH"
            elif kind == "RULE-SET" and value not in providers:
                self.warn(loc, "RULE-SET 未找到对应的 rule-providers 定义")
            elif kind in ("IP-CIDR", "IP-CIDR6", "SRC-IP-CIDR"):
                try:
                    value = str(ip_network(value, strict=False))
                except ValueError:
                    self.warn(loc, "请检查 IP 地址和 CIDR 前缀长度")
            elif kind in ("DOMAIN", "DOMAIN-SUFFIX", "DOMAIN-KEYWORD"):
                value = value.lower()
            if kind == "SUB-RULE":
                if target not in subrules:
                    self.warn(loc, "未找到对应的 sub-rules 定义")
                elif owner:
                    self.graph.add(owner, subrules[target])
            else:
                self.reference(loc, target)
            key = (kind, value)
            if key in seen:
                first, previous = seen[key]
                issue = "重复" if previous == target else "冲突"
                self.warn(loc, f"与第 {first} 条规则{issue}，相同条件优先匹配前者")
            else:
                seen[key] = (i, target)

    def report(self):
        if not any(k in self.config for k in (*_PORTS, "mode", "dns", "tun", "proxies", "proxy-groups",
                                              "proxy-providers", "rules", "rule-providers", "sub-rules", "listeners")):
            self.warn("顶层", "未识别到常见 Clash/Mihomo 配置项，请确认文件类型")
        self.settings()
        self.routes()
        providers = self.providers("rule-providers")
        subs = self.section(self.config, "sub-rules", dict)
        subrules = {name: f"sub-rules[{i}]" for i, name in enumerate(subs, 1)}
        self.rules(self.section(self.config, "rules", list), providers, subrules)
        for name, loc in subrules.items():
            if not isinstance(subs[name], list):
                self.warn(loc, "子规则应为列表")
            else:
                self.rules(subs[name], providers, subrules, loc)
        try:
            self.graph.prepare()
        except CycleError as exc:
            self.warn(exc.args[1][0], "存在循环引用，请打断依赖链")
        if self.total > _MAX_FINDINGS:
            self.findings.append(f"另有 {self.total - _MAX_FINDINGS} 项未展示，请修改后重新检查。")
        summary = f"发现 {self.total} 项疑点（序号从 1 开始）" if self.total else "未发现常见问题"
        return "\n".join([f"Clash/Mihomo 离线检查：{summary}", *self.findings,
                          "仅检查静态配置，未访问订阅或测试连通性，不代表内核一定能加载。"])


def _parse(raw: bytearray):
    if len(raw) > MAX_CONFIG_BYTES:
        raise _InvalidConfig(_TOO_LARGE)
    try:
        source = raw.decode("utf-8-sig")
        root = yaml.compose(source, Loader=_Loader)
        if not isinstance(root, yaml.MappingNode):
            raise _InvalidConfig("请提供单份 YAML 配置，顶层必须为映射。")
        return _expand(root), root, source
    except _InvalidConfig:
        raise
    except UnicodeError:
        raise _InvalidConfig("请发送 UTF-8 编码的 YAML 文本。") from None
    except (yaml.YAMLError, ValueError, OverflowError) as exc:
        # The Python scanner also raises numeric conversion errors for invalid Unicode escapes.
        mark = getattr(exc, "problem_mark", None)
        location = f"第 {mark.line + 1} 行、第 {mark.column + 1} 列：" if mark else ""
        raise _InvalidConfig(location + "YAML 语法错误，请检查缩进、引号、锚点和文档分隔符。") from None


def check_config(raw: bytearray) -> str:
    try:
        config, _, _ = _parse(raw)
    except _InvalidConfig as exc:
        return str(exc)
    return _Check(config).report()


_OPTIONS = {
    "mode": ("rule", "global", "direct"),
    "log-level": ("silent", "error", "warning", "info", "debug"),
    "dns.enhanced-mode": ("fake-ip", "redir-host", "normal"),
}
_SWITCHES = {"allow-lan", "ipv6", "unified-delay", "tcp-concurrent", "dns.enable"}


def _replacement(path, value):
    normalized = value.strip().lower()
    if path in _OPTIONS:
        if path == "log-level" and normalized == "warn":
            return "warning"
        if normalized in _OPTIONS[path] and normalized != value:
            return normalized
    elif path in _SWITCHES:
        if normalized in ("true", "yes", "on"):
            return "true"
        if normalized in ("false", "no", "off"):
            return "false"
    elif path in _PORTS and _port(normalized, 0) and str(int(normalized)) == normalized:
        return normalized
    return None


def _settings(root, config, source):
    for key, node in root.value:
        if key.value == "dns" and isinstance(node, yaml.MappingNode):
            # Mapping aliases refer back to the anchor's source span. Never rewrite
            # an anchored mapping, even when changing only the YAML scalar type.
            if source.startswith(("&", "!"), node.start_mark.index):
                continue
            for field, value in node.value:
                yield "dns." + field.value, config["dns"], field.value, value
        elif "." not in key.value:
            yield key.value, config, key.value, node


def _repair(raw, config, root, source):
    # Patch only literal spans. Serializing BaseLoader's all-string tree would change
    # scalar types and discard comments, anchors, merges and quoting.
    edits = []
    for path, section, key, scalar in _settings(root, config, source):
        if not isinstance(scalar, yaml.ScalarNode) or scalar.style not in (None, "'", '"'):
            continue
        new = _replacement(path, scalar.value)
        if new is None:
            continue
        start, end = scalar.start_mark.index, scalar.end_mark.index
        quote = scalar.style or ""
        old = source[start:end]
        if old != quote + scalar.value + quote or old == new:
            continue  # explicit tags, anchors, escapes, or already canonical
        edits.append((start, end, new, path))
        section[key] = new
    if not edits:
        return "未找到可安全自动修复的项目，未生成副本。\n" + _Check(config).report(), None

    parts = []
    pos = 0
    for start, end, new, _ in sorted(edits):
        parts.extend((source[pos:start], new))
        pos = end
    parts.append(source[pos:])
    fixed = "".join(parts).encode("utf-8-sig" if raw.startswith(b"\xef\xbb\xbf") else "utf-8")
    checked, _, _ = _parse(fixed)
    if checked != config:
        raise _InvalidConfig("修复会影响其他配置项（如锚点引用），未生成副本，请手动修改。")
    report = _Check(checked).report()
    keys = "、".join(path for _, _, _, path in edits)
    return f"已规范化 {keys} 的写法或类型。副本保留原凭据，请勿分享；使用前请核对。\n{report}", fixed


def _process(raw, command, arg):
    config, root, source = _parse(raw)
    if command == "match":
        return simulate(config, arg), None
    return _repair(raw, config, root, source)


async def _download(msg: Message, document: Document) -> bytearray:
    if not _yaml_file(document):
        raise _InvalidConfig("请发送扩展名为 .yaml 或 .yml 的 Clash/Mihomo 配置。")
    try:
        if (document.file_size or 0) > MAX_CONFIG_BYTES:
            raise _InvalidConfig(_TOO_LARGE)
        file = await msg.get_bot().get_file(document.file_id)
        if (file.file_size or 0) > MAX_CONFIG_BYTES:
            raise _InvalidConfig(_TOO_LARGE)
        if not file.file_path:
            raise _InvalidConfig("无法下载配置，请重新发送。")
        return await file.download_as_bytearray()
    except _InvalidConfig:
        raise
    except (TelegramError, ValueError) as exc:
        log.warning("configuration download failed (%s)", type(exc).__name__)
        raise _InvalidConfig("暂时无法从 Telegram 下载配置，请稍后再试。") from None


async def inspect_config(msg: Message, document: Document) -> None:
    try:
        raw = await _download(msg, document)
        report = await asyncio.to_thread(check_config, raw)
    except _InvalidConfig as exc:
        report = str(exc)
    await msg.reply_text(report)


async def config_tool(msg: Message, document: Document | None, command: str, arg: str) -> None:
    if msg.chat.type != "private":
        await msg.reply_text("配置修复和规则模拟仅限私聊，请勿在群里发送配置。")
        return
    document = document or msg.document
    if not document and msg.reply_to_message:
        document = msg.reply_to_message.document
    if command not in ("repair", "match"):
        raise ValueError("Unsupported configuration tool")
    if not document or (command == "match" and not arg.strip()):
        usage = "/match example.org" if command == "match" else "/repair"
        await msg.reply_text(f"请把 {usage} 写在 .yaml 或 .yml 文件说明里，或用该命令回复配置文件。")
        return
    try:
        raw = await _download(msg, document)
        report, fixed = await asyncio.to_thread(_process, raw, command, arg)
    except _InvalidConfig as exc:
        await msg.reply_text(str(exc))
        return
    if fixed:
        await msg.reply_document(fixed, filename="repaired.yaml", protect_content=True)
    await msg.reply_text(report, protect_content=True)
