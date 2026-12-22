"""Look for related issue titles before publishing a Telegram draft."""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

from .github import GitHub, GitHubIssue

_PREFIX = re.compile(r"^\s*(?:\[[^\]]{1,32}\]|【[^】]{1,32}】)\s*")
_WORDS = re.compile(r"[a-z0-9][a-z0-9_.+-]*|[\u3400-\u9fff]+", re.I)


@dataclass(frozen=True)
class DuplicateChoice:
    user_id: int
    with_image: bool
    numbers: tuple[int, ...]


def _normalized(title: str) -> str:
    return "".join(_WORDS.findall(_PREFIX.sub("", title))).casefold()


async def similar_issues(github: GitHub, title: str) -> list[GitHubIssue]:
    clean = _PREFIX.sub("", title)
    words = _WORDS.findall(clean)
    if not words:
        return []
    # Search by an anchor rather than requiring every word to match. Chinese
    # titles often have no whitespace, so use a short phrase on each end.
    anchors = []
    for word in words:
        if word.isascii():
            if word.lower() not in {"the", "with", "and", "for", "arkclash"}:
                anchors.append(word[:48])
        else:
            anchors.append(word[:3])
            if len(word) > 3:
                anchors.append(word[-3:])
    anchors = [w for w in anchors if len(w) >= 2] or [clean[:48]]
    target = _normalized(title)
    matches = {}
    for anchor in dict.fromkeys((anchors[0], anchors[-1])):
        issues, _ = await github.search_issues(anchor, per_page=15, title_only=True)
        for issue in issues:
            candidate = _normalized(issue.title)
            if not candidate:
                continue
            score = SequenceMatcher(None, target, candidate, autojunk=False).ratio()
            if min(len(target), len(candidate)) >= 4 and (target in candidate or candidate in target):
                score = max(score, 0.8)
            if score >= 0.55:
                matches[issue.number] = (score, issue)
        if any(score == 1 for score, _ in matches.values()):
            break
    ranked = sorted(matches.values(), key=lambda item: (item[0], item[1].state == "open", item[1].number), reverse=True)
    return [issue for _, issue in ranked[:3]]
