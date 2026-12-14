from __future__ import annotations

import httpx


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

    async def close(self) -> None:
        await self.client.aclose()
