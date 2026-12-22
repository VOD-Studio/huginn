"""Combine chat issue drafts without publishing their transcript references."""

import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

# Match only the start of a build_entries entry, never quoted text or reply targets.
# Maintainer responses are context, not additional user reports.
_ENTRY = re.compile(r"^#(\d+) \[(\d\d-\d\d) \d\d:\d\d\] (用户\d+)(?: 回复#\d+)?: ")
_HEADING = re.compile(r"^#{1,6}\s+(.+?)\s*$")
_REFERENCE = re.compile(r"(?:(?:回复|消息号?|图片)[ \t]*)?[#＃][ \t]*\d+")


def _public(text: str) -> str:
    return _REFERENCE.sub("", re.sub(r"用户[ \t]*\d+", "用户", text)).strip()


def _sections(body: str):
    heading = ""
    lines = []
    fence = ""
    for line in body.splitlines():
        if fence:
            if line.strip() == fence:
                fence = ""
        elif match := re.match(r"^\s*(`{3,}|~{3,})", line):
            fence = match[1]
        elif match := _HEADING.match(line):
            yield heading, "\n".join(lines).strip()
            heading = match[1].rstrip("：:")
            if heading.startswith(("来源：", "来源:")):
                heading = "来源"
            lines = []
            continue
        lines.append(line)
    yield heading, "\n".join(lines).strip()


@dataclass
class _Group:
    title: str
    scope: str
    description: str
    ids: set[int] = field(default_factory=set)
    labels: dict[str, None] = field(default_factory=dict)
    missing: set[str] | None = None
    risks: dict[str, None] = field(default_factory=dict)
    sections: dict[str, list[str]] = field(default_factory=dict)

    def matches(self, scope: str, description: str, ids: set[int]) -> bool:
        if self.scope != scope or not description:
            return False
        if self.description == description:
            return True
        # A single message may mention unrelated failures. Require both shared
        # evidence and a close title with the same outcome, excluding the scope.
        return (
            not self.ids.isdisjoint(ids)
            and self.description[-2:] == description[-2:]
            and SequenceMatcher(None, self.description, description).ratio() >= 0.85
        )

    def add(self, issue: dict, ids: set[int]) -> None:
        self.ids.update(ids)
        self.labels.update(dict.fromkeys(issue.get("labels", [])))
        self.risks.update(dict.fromkeys(issue.get("risks", [])))
        missing = set(issue.get("missing", []))
        self.missing = missing if self.missing is None else self.missing & missing
        for heading, text in _sections(_public(issue["body"])):
            if not heading and not text:
                continue
            parts = self.sections.setdefault(heading, [])
            if heading != "来源" and text and text != "未提及" and text not in parts:
                parts.append(text)

    def draft(self, sources: dict[int, tuple[int, str, str]]) -> dict:
        blocks = []
        for heading, parts in self.sections.items():
            if heading == "来源":
                continue
            prefix = f"### {heading}\n" if heading else ""
            blocks.append(prefix + ("\n\n".join(parts) or "未提及"))
        if self.ids:
            # Transcript order, not model citation order or MM-DD sorting, spans New Year.
            reports = [sources[mid] for mid in self.ids]
            first, last = min(reports)[1], max(reports)[1]
            dates = first if first == last else f"{first} 至 {last}"
            count = len({author for _, _, author in reports})
            blocks.append(f"### 来源\nTelegram 用户群反馈，{count} 位用户提及（{dates}）")
        elif "来源" in self.sections:
            blocks.append("### 来源\nTelegram 用户群反馈")
        result = {"title": self.title, "body": "\n\n".join(blocks), "labels": list(self.labels)}
        if self.missing:
            result["missing"] = sorted(self.missing)
        if self.risks:
            result["risks"] = list(self.risks)
        return result


def aggregate_issues(issues: list[dict], entries: list[str]) -> list[dict]:
    """Merge repeated candidates in first-seen order, using only verified user citations."""
    if not issues:
        return []
    sources = {}
    for index, entry in enumerate(entries):
        if match := _ENTRY.match(entry):
            mid, day, author = match.groups()
            sources[int(mid)] = (index, day, author)

    groups: list[_Group] = []
    for issue in issues:
        title = _public(issue["title"])
        key = re.sub(r"\s+", "", title.casefold()).rstrip("。.!！?？")
        scope, _, description = key.rpartition("]")
        ids = {mid for mid in issue.get("source_ids", []) if type(mid) is int and mid in sources}
        group = next((g for g in groups if g.matches(scope, description, ids)), None)
        if group is None:
            group = _Group(title, scope, description)
            groups.append(group)
        group.add(issue, ids)
    return [group.draft(sources) for group in groups]
