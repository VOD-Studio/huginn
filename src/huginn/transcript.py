"""Turns stored messages into the text the model reads."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, tzinfo

from .redact import redact

OWNER_ALIAS = "维护者"


@dataclass(frozen=True)
class ChatLine:
    message_id: int
    date: int
    sender_key: str
    reply_to: int | None
    text: str
    image_file_id: str | None = None


def build_entries(lines: list[ChatLine], tz: tzinfo, owner_key: str) -> tuple[list[str], int]:
    """One entry per message, senders replaced by aliases. Returns (entries, number of speakers)."""
    aliases: dict[str, str] = {}
    entries = []
    for line in lines:
        alias = aliases.get(line.sender_key)
        if alias is None:
            others = sum(1 for key in aliases if key != owner_key)
            alias = OWNER_ALIAS if line.sender_key == owner_key else f"用户{others + 1}"
            aliases[line.sender_key] = alias
        ts = datetime.fromtimestamp(line.date, tz).strftime("%m-%d %H:%M")
        reply = f" 回复#{line.reply_to}" if line.reply_to else ""
        text = redact(line.text).strip().replace("\n", "\n    ")
        entries.append(f"#{line.message_id} [{ts}] {alias}{reply}: {text}")
    return entries, len(aliases)


def chunk_entries(entries: list[str], limit: int) -> list[str]:
    """Groups entries into chunks of at most `limit` characters, never splitting an entry."""
    chunks: list[str] = []
    current: list[str] = []
    size = 0
    for entry in entries:
        if len(entry) > limit:
            entry = entry[: limit - 20] + " …（过长，已截断）"
        if current and size + len(entry) + 1 > limit:
            chunks.append("\n".join(current))
            current, size = [], 0
        current.append(entry)
        size += len(entry) + 1
    if current:
        chunks.append("\n".join(current))
    return chunks


def chunk_message_ids(chunk: str) -> set[int]:
    """Returns message IDs whose entries appear in a chunk produced by `build_entries`."""
    ids: set[int] = set()
    for line in chunk.splitlines():
        if line.startswith("#"):
            head = line[1:].split(" ", 1)[0]
            if head.isdigit():
                ids.add(int(head))
    return ids
