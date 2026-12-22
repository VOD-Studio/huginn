from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from zoneinfo import ZoneInfo

DEFAULT_LABELS = ("bug", "enhancement", "needs-triage", "needs-info", "needs-device")


class ConfigError(RuntimeError):
    pass


def _str(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or default


def _required(name: str) -> str:
    value = _str(name)
    if value is None:
        raise ConfigError(f"missing environment variable {name}")
    return value


def _int(name: str, default: int) -> int:
    value = _str(name)
    if value is None:
        return default
    try:
        return int(value)
    except ValueError:
        raise ConfigError(f"{name} must be an integer, got {value!r}") from None


def _owner_id() -> int:
    _required("TELEGRAM_OWNER_ID")
    owner = _int("TELEGRAM_OWNER_ID", 0)
    if owner <= 0:
        raise ConfigError("TELEGRAM_OWNER_ID must be a positive Telegram user id")
    return owner


def _user_ids(name: str) -> frozenset[int]:
    ids = set()
    for entry in (_str(name) or "").split(","):
        value = entry.strip()
        if not value:
            continue
        if not value.isascii() or not value.isdecimal() or int(value) <= 0:
            raise ConfigError(f"{name} must contain positive Telegram user ids separated by commas")
        ids.add(int(value))
    return frozenset(ids)


@dataclass(frozen=True)
class Config:
    bot_token: str
    owner_id: int
    openai_api_key: str
    openai_base_url: str | None
    model: str
    reasoning_effort: str
    github_token: str | None
    github_repo: str
    labels: tuple[str, ...]
    db_path: Path
    tz: ZoneInfo
    retention_days: int
    default_count: int
    max_count: int
    chunk_chars: int
    image_model: str = "gpt-image-2.5-sunburst"
    extra_chat_ids: frozenset[int] = frozenset()
    extra_admin_ids: frozenset[int] = frozenset()
    max_summary_images: int = 20
    fast_model: str | None = None
    web_model: str | None = None
    welcome_chat_id: int = 0

    @property
    def admin_ids(self) -> frozenset[int]:
        return self.extra_admin_ids | {self.owner_id}

    @property
    def chat_user_ids(self) -> frozenset[int]:
        return self.extra_chat_ids | self.admin_ids

    @classmethod
    def from_env(cls) -> Config:
        labels = tuple(
            label.strip()
            for label in (_str("HUGINN_LABELS") or "").split(",")
            if label.strip()
        )
        return cls(
            bot_token=_required("TELEGRAM_BOT_TOKEN"),
            owner_id=_owner_id(),
            extra_chat_ids=_user_ids("TELEGRAM_CHAT_USER_IDS"),
            extra_admin_ids=_user_ids("TELEGRAM_ADMIN_IDS"),
            openai_api_key=_required("OPENAI_API_KEY"),
            openai_base_url=_str("OPENAI_BASE_URL"),
            model=_str("OPENAI_MODEL", "gpt-6.1-terra"),
            fast_model=_str("OPENAI_FAST_MODEL"),
            web_model=_str("OPENAI_WEB_MODEL"),
            welcome_chat_id=_int("HUGINN_WELCOME_CHAT_ID", 0),
            image_model=_str("OPENAI_IMAGE_MODEL", "gpt-image-2.5-sunburst"),
            reasoning_effort=_str("OPENAI_REASONING_EFFORT", "high"),
            github_token=_str("GITHUB_TOKEN"),
            github_repo=_str("GITHUB_REPO", "VOD-Studio/ArkClash"),
            labels=labels or DEFAULT_LABELS,
            db_path=Path(_str("HUGINN_DB", "huginn.db")),
            tz=ZoneInfo(_str("HUGINN_TZ", "Asia/Shanghai")),
            retention_days=_int("HUGINN_RETENTION_DAYS", 30),
            default_count=_int("HUGINN_DEFAULT_COUNT", 200),
            max_count=_int("HUGINN_MAX_COUNT", 2000),
            chunk_chars=_int("HUGINN_CHUNK_CHARS", 60000),
            max_summary_images=max(0, _int("HUGINN_MAX_SUMMARY_IMAGES", 20)),
        )
