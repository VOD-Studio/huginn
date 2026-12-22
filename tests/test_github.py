import asyncio
import json
from functools import partial

import httpx
import pytest

from huginn.github import GitHub, GitHubError, GitHubIssue, IssueConflict


ORIGINAL = GitHubIssue(42, "Old", "", ["bug", "ui"], "2026-01-01T00:00:00Z", "closed")


def issue(**changes):
    return {
        "number": 42, "title": "Old", "body": None, "updated_at": ORIGINAL.updated_at, "state": "closed",
        "labels": [{"name": "bug"}, {"name": "ui"}], **changes,
    }


@pytest.fixture
def github(monkeypatch):
    requests = []
    responses = []

    def respond(request):
        assert request.url == "https://api.github.com/repos/org/repo/issues/42"
        requests.append((request.method, json.loads(request.content) if request.content else None))
        return responses.pop(0)

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport, follow_redirects=True))
    gh = GitHub("test", "org/repo")
    yield gh, requests, responses
    asyncio.run(gh.close())


def test_get_issue(github):
    gh, requests, responses = github
    responses.append(httpx.Response(200, json=issue()))
    assert asyncio.run(gh.get_issue(42)) == ORIGINAL
    assert requests == [("GET", None)]


@pytest.mark.parametrize("response", [
    httpx.Response(200, json=issue(pull_request={})),
    httpx.Response(200, json=issue(number=43)),
    httpx.Response(301, headers={"Location": "https://api.github.com/repos/other/repo/issues/42"}),
    httpx.Response(404, json={"message": "Not Found"}),
])
def test_reject_invalid_target(github, response):
    gh, requests, responses = github
    responses.append(response)
    with pytest.raises(GitHubError):
        asyncio.run(gh.update_issue(ORIGINAL, title="New", body="", labels=ORIGINAL.labels))
    assert requests == [("GET", None)]


@pytest.mark.parametrize("remote", [
    issue(updated_at="2026-01-01T00:00:01Z"), issue(title="Edited"), issue(body="Edited"), issue(labels=[]),
])
def test_conflict_prevents_patch(github, remote):
    gh, requests, responses = github
    responses.append(httpx.Response(200, json=remote))
    with pytest.raises(IssueConflict):
        asyncio.run(gh.update_issue(ORIGINAL, title="New", body="", labels=ORIGINAL.labels))
    assert requests == [("GET", None)]


def test_patch_only_changed_fields(github):
    gh, requests, responses = github
    responses.extend([
        httpx.Response(200, json=issue()),
        httpx.Response(200, json=issue(title="New", body="Text")),
    ])
    asyncio.run(gh.update_issue(ORIGINAL, title="New", body="Text", labels=["ui", "bug"]))
    assert requests == [("GET", None), ("PATCH", {"title": "New", "body": "Text"})]


def test_label_reordering_requires_no_patch(github):
    gh, requests, responses = github
    responses.append(httpx.Response(200, json=issue(labels=[{"name": "ui"}, {"name": "bug"}])))
    asyncio.run(gh.update_issue(ORIGINAL, title="Old", body="", labels=["ui", "bug"]))
    assert requests == [("GET", None)]


def test_ignored_label_removal_is_not_success(github):
    gh, requests, responses = github
    responses.extend([httpx.Response(200, json=issue()), httpx.Response(200, json=issue())])
    with pytest.raises(GitHubError, match="标签"):
        asyncio.run(gh.update_issue(ORIGINAL, title="Old", body="", labels=[]))
    assert requests == [("GET", None), ("PATCH", {"labels": []})]


@pytest.mark.parametrize("result", [issue(), issue(title="New", number=43), issue(title="New", pull_request={})])
def test_validate_patch_response(github, result):
    gh, _, responses = github
    responses.extend([httpx.Response(200, json=issue()), httpx.Response(200, json=result)])
    with pytest.raises(GitHubError):
        asyncio.run(gh.update_issue(ORIGINAL, title="New", body="", labels=ORIGINAL.labels))
