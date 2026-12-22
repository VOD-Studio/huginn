"""User-maintained, private-only preferences. Never mine conversations for facts."""

from __future__ import annotations

import re

from .redact import redact
from .store import Store

_FIELDS = ("设备", "系统", "配置", "偏好")
_SECRET = re.compile(
    r"://|www\.|@|(?:\d{1,3}\.){3}\d{1,3}|[a-f0-9]*:[a-f0-9]*:|[A-Za-z0-9_=-]{32,}|"
    r"password|passwd|secret|token|api[-_ ]?key|private[-_ ]?key|uuid|bearer|密码|口令|密钥|令牌|订阅地址|验证码",
    re.I,
)
_HELP = "私聊 /remember 设备 Mate 70 保存或替换一项，可选：设备、系统、配置、偏好。不要提供账号、凭据或完整配置。"


class Memory:
    def __init__(self, store: Store):
        self.db = store.db
        self.db.execute("""CREATE TABLE IF NOT EXISTS private_memory (
            user_id INTEGER NOT NULL, field TEXT NOT NULL, value TEXT NOT NULL,
            PRIMARY KEY (user_id, field)
        )""")

    def context(self, user_id: int) -> str:
        rows = self.db.execute("SELECT field, value FROM private_memory WHERE user_id=? ORDER BY field", (user_id,))
        return "\n".join(f"{field}：{value}" for field, value in rows)

    def show(self, user_id: int) -> str:
        values = self.context(user_id) or "未开启，尚未保存任何信息。"
        return (f"长期记忆 · 仅用于你自己的私聊回答和诊断\n{values}\n\n{_HELP}\n"
                "只保存你主动指定的内容。/new 不删除记忆；/forget 设备 删除单项，/forget all 清除全部并关闭。")

    def save(self, user_id: int, arg: str) -> str:
        match = re.fullmatch(r"(设备|系统|配置|偏好)[ ：:]+(.{1,120})", arg.strip())
        if not match or not (value := match[2].strip()):
            return _HELP + "每项限一行、120 字。"
        if not value.isprintable() or _SECRET.search(value) or redact(value) != value:
            return "内容可能含有敏感信息，未保存。请只填写设备、系统版本或简短偏好。"
        self.db.execute("INSERT OR REPLACE INTO private_memory VALUES (?,?,?)", (user_id, match[1], value))
        return f"已记住{match[1]}，仅用于私聊。/memory 查看，/forget {match[1]} 删除。"

    def forget(self, user_id: int, field: str) -> str:
        if field == "all":
            self.db.execute("DELETE FROM private_memory WHERE user_id=?", (user_id,))
            return "已清除全部长期记忆。"
        if field not in _FIELDS:
            raise ValueError("请指定设备、系统、配置或偏好，例如 /forget 系统。/forget all 清除全部。")
        self.db.execute("DELETE FROM private_memory WHERE user_id=? AND field=?", (user_id, field))
        return f"已清除{field}记忆。"
