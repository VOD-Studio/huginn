from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass
from typing import Any

import httpx

IMAGE_BRANCH = "huginn-issue-images"


class GitHubError(RuntimeError):
    def __init__(self, message: str, *, retry_after: float | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class IssueConflict(GitHubError):
    pass


@dataclass(frozen=True)
class GitHubIssue:
    number: int
    title: str
    body: str
    labels: list[str]
    updated_at: str
    state: str
    comments: int = 0


@dataclass(frozen=True)
class IssueComment:
    id: int
    author: str
    body: str
    created_at: str
    url: str


def _retry_after(resp: httpx.Response) -> float | None:
    if resp.status_code not in (403, 429):
        return None
    delay = resp.headers.get("Retry-After", "")
    if delay.isdecimal():
        return float(delay)
    if resp.headers.get("X-RateLimit-Remaining") == "0":
        reset = resp.headers.get("X-RateLimit-Reset", "")
        return max(1.0, float(reset) - time.time()) if reset.isdecimal() else 60.0
    if resp.status_code == 429 or "secondary rate limit" in resp.text.lower():
        return 60.0
    return None


def _json(resp: httpx.Response, status: int = 200) -> Any:
    if resp.status_code != status:
        raise GitHubError(f"GitHub 返回 {resp.status_code}：{resp.text[:300]}", retry_after=_retry_after(resp))
    try:
        return resp.json()
    except ValueError as exc:
        raise GitHubError("GitHub 返回的 JSON 无效。") from exc


def _parse_issue(data: Any, repo: str, number: int | None = None) -> GitHubIssue:
    if not isinstance(data, dict):
        raise GitHubError("GitHub 返回的 Issue 格式错误。")
    if "pull_request" in data:
        raise GitHubError("此操作不支持 Pull Request。")
    if number is not None and data.get("number") != number:
        raise GitHubError("GitHub 返回的 Issue 编号不匹配。")
    # Search is not a repository endpoint: never infer a hit's repository from the query.
    if number is None or "repository_url" in data:
        if str(data.get("repository_url")).lower() != f"https://api.github.com/repos/{repo}".lower():
            raise GitHubError("GitHub 返回的 Issue 仓库不匹配。")
    number = data.get("number")
    comments = data.get("comments", 0)
    labels = data.get("labels")
    if (
        type(number) is not int or number <= 0 or type(comments) is not int or comments < 0
        or not isinstance(data.get("title"), str) or not isinstance(data.get("updated_at"), str)
        or not isinstance(data.get("body"), (str, type(None))) or data.get("state") not in ("open", "closed")
        or not isinstance(labels, list)
        or not all(isinstance(label, dict) and isinstance(label.get("name"), str) for label in labels)
    ):
        raise GitHubError("GitHub 返回的 Issue 格式错误。")
    return GitHubIssue(
        number, data["title"], data.get("body") or "",
        [label["name"] for label in labels], data["updated_at"], data["state"], comments,
    )


def _parse_comment(data: Any, repo: str, number: int) -> IssueComment:
    if not isinstance(data, dict):
        raise GitHubError("GitHub 返回的评论格式错误。")
    comment_id = data.get("id")
    user = data.get("user")
    author = "ghost" if user is None else user.get("login") if isinstance(user, dict) else None
    if (
        type(comment_id) is not int or comment_id <= 0 or not isinstance(author, str)
        or not isinstance(data.get("body"), str) or not isinstance(data.get("created_at"), str)
    ):
        raise GitHubError("GitHub 返回的评论格式错误。")
    url = f"https://github.com/{repo}/issues/{number}#issuecomment-{comment_id}"
    issue_url = f"https://api.github.com/repos/{repo}/issues/{number}"
    if (
        str(data.get("html_url")).lower() != url.lower()
        or str(data.get("issue_url", issue_url)).lower() != issue_url.lower()
    ):
        raise GitHubError("GitHub 返回的评论与目标 Issue 不匹配。")
    return IssueComment(comment_id, author, data["body"], data["created_at"], data["html_url"])


def _pagination(page: int, per_page: int) -> dict[str, int]:
    if page < 1 or not 1 <= per_page <= 100:
        raise GitHubError("GitHub 分页参数无效。")
    return {"page": page, "per_page": per_page}


class GitHub:
    def __init__(self, token: str, repo: str):
        self.repo = repo
        self.client = httpx.AsyncClient(
            base_url="https://api.github.com",
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "huginn-bot",
            },
            timeout=30,
        )

    async def create_issue(self, title: str, body: str, labels: list[str]) -> str:
        resp = await self.client.post(f"/repos/{self.repo}/issues", json={"title": title, "body": body, "labels": labels})
        if resp.status_code != 201:
            try:
                message = resp.json().get("message", resp.text)
            except ValueError:
                message = resp.text
            raise GitHubError(f"GitHub 返回 {resp.status_code}：{message[:300]}")
        return resp.json()["html_url"]

    async def get_issue(self, number: int) -> GitHubIssue:
        resp = await self.client.get(f"/repos/{self.repo}/issues/{number}", follow_redirects=False)
        return _parse_issue(_json(resp), self.repo, number)

    async def search_issues(
        self, query: str, *, page: int = 1, per_page: int = 5, title_only: bool = False,
        completed_only: bool = False,
    ) -> tuple[list[GitHubIssue], bool]:
        params = _pagination(page, per_page)
        # Quote each term independently for AND semantics, with no user-controlled quote or escape.
        terms = query.replace('"', " ").replace("\\", " ").split()
        if not terms:
            raise GitHubError("请输入搜索关键词。")
        if (page - 1) * per_page >= 1000:
            return [], False
        keywords = " ".join(f'"{term}"' for term in terms)
        fields = "title" if title_only else "title,body"
        if completed_only and not title_only:
            fields += ",comments"
        q = f"repo:{self.repo} is:issue in:{fields} {keywords}"
        if completed_only:
            q += " is:closed reason:completed"
        resp = await self.client.get("/search/issues", params={"q": q, **params}, follow_redirects=False)
        data = _json(resp)
        if (
            not isinstance(data, dict) or not isinstance(data.get("items"), list)
            or type(data.get("total_count")) is not int or data["total_count"] < 0
        ):
            raise GitHubError("GitHub 返回的搜索结果格式错误。")
        issues = []
        for item in data["items"]:
            if isinstance(item, dict) and "pull_request" in item:
                continue
            issue = _parse_issue(item, self.repo)
            if completed_only and (issue.state != "closed" or item.get("state_reason") != "completed"):
                continue
            issues.append(issue)
        return issues, page * per_page < min(data["total_count"], 1000)

    async def issue_comments(self, number: int, *, page: int = 1, per_page: int = 5) -> list[IssueComment]:
        # GitHub lists issue comments by ascending ID.
        resp = await self.client.get(
            f"/repos/{self.repo}/issues/{number}/comments",
            params=_pagination(page, per_page), follow_redirects=False,
        )
        data = _json(resp)
        if not isinstance(data, list):
            raise GitHubError("GitHub 返回的评论列表格式错误。")
        return [_parse_comment(item, self.repo, number) for item in data]

    async def add_comment(self, number: int, body: str) -> str:
        await self.get_issue(number)  # GitHub's comment endpoint also accepts pull requests.
        resp = await self.client.post(
            f"/repos/{self.repo}/issues/{number}/comments", json={"body": body}, follow_redirects=False,
        )
        return _parse_comment(_json(resp, 201), self.repo, number).url

    async def _check_current(self, original: GitHubIssue) -> None:
        current = await self.get_issue(original.number)
        if (
            current.updated_at != original.updated_at or current.title != original.title
            or current.body != original.body or set(current.labels) != set(original.labels)
            or current.state != original.state or current.comments != original.comments
        ):
            raise IssueConflict("Issue 已在 GitHub 上更新，请重新加载后再操作。")

    async def set_issue_state(self, original: GitHubIssue, state: str) -> None:
        if state not in ("open", "closed"):
            raise GitHubError("Issue 状态无效。")
        await self._check_current(original)
        if state == original.state:
            return
        resp = await self.client.patch(
            f"/repos/{self.repo}/issues/{original.number}", json={"state": state}, follow_redirects=False,
        )
        updated = _parse_issue(_json(resp), self.repo, original.number)
        if updated.state != state:
            raise GitHubError("GitHub 返回的状态与预期不符，请检查 Issue 的实际状态。")

    async def update_issue(self, original: GitHubIssue, *, title: str, body: str, labels: list[str]) -> None:
        await self._check_current(original)
        original_labels = set(original.labels)

        changes: dict[str, str | list[str]] = {}
        if title != original.title:
            changes["title"] = title
        if body != original.body:
            changes["body"] = body
        expected_labels = set(labels)
        if expected_labels != original_labels:
            changes["labels"] = labels
        if not changes:
            return

        resp = await self.client.patch(
            f"/repos/{self.repo}/issues/{original.number}", json=changes, follow_redirects=False,
        )
        updated = _parse_issue(_json(resp), self.repo, original.number)
        if set(updated.labels) != expected_labels:
            raise GitHubError("GitHub 返回的标签与预期不符，请检查标签权限和 Issue 的实际内容。")
        if updated.title != title or updated.body != body:
            raise GitHubError("GitHub 返回的标题或正文与预期不符，请检查 Issue 的实际内容。")

    async def upload_issue_image(self, jpeg_base64: str) -> str:
        repo = f"/repos/{self.repo}"
        branch = await self.client.get(f"{repo}/git/ref/heads/{IMAGE_BRANCH}")
        if branch.status_code == 404:
            head = await self.client.get(f"{repo}/commits/HEAD", headers={"Accept": "application/vnd.github.sha"})
            head.raise_for_status()
            branch = await self.client.post(
                f"{repo}/git/refs", json={"ref": f"refs/heads/{IMAGE_BRANCH}", "sha": head.text.strip()},
            )
            if branch.status_code == 422:  # Another draft may have initialized the branch.
                branch = await self.client.get(f"{repo}/git/ref/heads/{IMAGE_BRANCH}")
        branch.raise_for_status()

        digest = hashlib.sha256(jpeg_base64.encode("ascii")).hexdigest()
        path = f"screenshots/{digest}.jpg"
        endpoint = f"{repo}/contents/{path}"
        response = await self.client.put(endpoint, json={
            "message": "Add issue screenshot", "content": jpeg_base64, "branch": IMAGE_BRANCH,
        })
        if response.status_code in (409, 422):
            # A previous attempt may have uploaded the image before issue creation failed.
            existing = await self.client.get(endpoint, params={"ref": IMAGE_BRANCH})
            if existing.is_success and existing.json()["type"] == "file":
                return existing.json()["html_url"] + "?raw=true"
        response.raise_for_status()
        return response.json()["content"]["html_url"] + "?raw=true"

    async def close(self) -> None:
        await self.client.aclose()
