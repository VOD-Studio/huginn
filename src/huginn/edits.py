"""Issue edits are short-lived proposals, never new drafts or ownership records."""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import unified_diff

from .github import GitHubIssue
from .llm import IssueDraft
from .redact import redact


_EDIT = re.compile(r"^(?:请)?(?:帮我)?(?:修改|编辑|更新|给|把)\s*(?:issue\s*)?#([1-9][0-9]{0,9})(?![0-9])(.*)$", re.I | re.S)
_COMMAND = re.compile(r"^#?([1-9][0-9]{0,9})(?![0-9])(.*)$", re.S)


def edit_request(text: str, *, command: bool = False) -> tuple[int, str] | None:
    match = (_COMMAND if command else _EDIT).match(text.strip())
    if not match:
        return None
    return int(match[1]), match[2].lstrip(" \n\t：:，,")


@dataclass(frozen=True)
class IssueEdit:
    user_id: int
    original: GitHubIssue
    proposed: IssueDraft
    images: tuple[str, ...]

    def preview(self) -> str:
        old, new = self.original, self.proposed
        changes = []
        if new.title != old.title:
            changes.append(f"标题：{redact(old.title)} → {new.title}")
        if set(new.labels) != set(old.labels):
            changes.append(f"标签：{', '.join(old.labels) or '无'} → {', '.join(new.labels) or '无'}")
        if new.body != old.body:
            diff = unified_diff(redact(old.body).splitlines(), new.body.splitlines(), n=2, lineterm='')
            next(diff, None)
            next(diff, None)
            changes.append("正文（- 删除，+ 新增）：\n" + "\n".join(diff))
        if self.images:
            changes.append(f"将上传并在正文末尾追加 {len(self.images)} 张截图。图片会公开保存在仓库，图中文字不会打码。")
        return "\n\n".join(changes)
