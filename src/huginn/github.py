from __future__ import annotations

import hashlib
from dataclasses import dataclass

import httpx

IMAGE_BRANCH = "huginn-issue-images"


class GitHubError(RuntimeError):
    pass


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


def _parse_issue(resp: httpx.Response, number: int) -> GitHubIssue:
    if resp.status_code != 200:
        raise GitHubError(f"GitHub 返回 {resp.status_code}：{resp.text[:300]}")
    data = resp.json()
    if "pull_request" in data:
        raise GitHubError("不能编辑 Pull Request。")
    if data.get("number") != number:
        raise GitHubError("GitHub 返回的 Issue 编号不匹配。")
    return GitHubIssue(
        number, data["title"], data["body"] or "",
        [label["name"] for label in data["labels"]], data["updated_at"], data["state"],
    )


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
        return _parse_issue(resp, number)

    async def update_issue(self, original: GitHubIssue, *, title: str, body: str, labels: list[str]) -> None:
        current = await self.get_issue(original.number)
        original_labels = set(original.labels)
        if (
            current.updated_at != original.updated_at or current.title != original.title
            or current.body != original.body or set(current.labels) != original_labels
        ):
            raise IssueConflict("Issue 已在 GitHub 上更新，请重新加载后再编辑。")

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
        updated = _parse_issue(resp, original.number)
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
