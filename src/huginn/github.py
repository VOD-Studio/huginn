from __future__ import annotations

import hashlib

import httpx

IMAGE_BRANCH = "huginn-issue-images"


class GitHubError(RuntimeError):
    pass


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
