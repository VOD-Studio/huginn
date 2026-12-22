import asyncio
import json
from dataclasses import replace
from functools import partial

import httpx
import pytest

from huginn.github import GitHub, GitHubError, GitHubIssue, IssueComment, IssueConflict


ORIGINAL = GitHubIssue(42, "Old", "", ["bug", "ui"], "2026-01-01T00:00:00Z", "closed")
REPO_URL = "https://api.github.com/repos/org/repo"
ISSUE_URL = f"{REPO_URL}/issues/42"
COMMENT_URL = "https://github.com/org/repo/issues/42#issuecomment-101"


def issue(**changes):
    return {
        "number": 42, "title": "Old", "body": None, "updated_at": ORIGINAL.updated_at, "state": "closed",
        "repository_url": REPO_URL, "labels": [{"name": "bug"}, {"name": "ui"}], **changes,
    }


def comment(**changes):
    return {
        "id": 101, "user": {"login": "octocat"}, "body": "补充", "created_at": ORIGINAL.updated_at,
        "issue_url": ISSUE_URL, "html_url": COMMENT_URL, **changes,
    }


@pytest.fixture
def github(monkeypatch):
    requests = []
    responses = []

    def respond(request):
        assert str(request.url).split("?")[0] in (ISSUE_URL, f"{ISSUE_URL}/comments", "https://api.github.com/search/issues")
        requests.append((request.method, json.loads(request.content) if request.content else None))
        return responses.pop(0)

    transport = httpx.MockTransport(respond)
    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=transport, follow_redirects=True))
    gh = GitHub("test", "org/repo")
    yield gh, requests, responses
    asyncio.run(gh.close())


def test_get_issue(github):
    gh, requests, responses = github
    response = httpx.Response(200, json=issue(comments=3))
    responses.append(response)
    assert asyncio.run(gh.get_issue(42)) == replace(ORIGINAL, comments=3)
    assert response.request.url == ISSUE_URL
    assert requests == [("GET", None)]


@pytest.mark.parametrize("response", [
    httpx.Response(200, json=issue(pull_request={})),
    httpx.Response(200, json=issue(number=43)),
    httpx.Response(200, json=issue(repository_url=f"{REPO_URL}-other")),
    httpx.Response(200, json=issue(comments=-1)),
    httpx.Response(200, text="<html>unexpected</html>"),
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


def test_literal_scoped_search(github):
    gh, requests, responses = github
    response = httpx.Response(200, json={
        "total_count": 5, "items": [issue(repository_url=REPO_URL.upper()), issue(number=43, pull_request={})],
    })
    responses.append(response)
    hits, more = asyncio.run(gh.search_issues('TUN " OR repo:evil/x \\" is:pr', page=2, per_page=2))
    assert (hits, more) == ([ORIGINAL], True)
    assert requests == [("GET", None)]
    assert response.request.url.path == "/search/issues"
    assert dict(response.request.url.params) == {
        "q": 'repo:org/repo is:issue in:title,body "TUN" "OR" "repo:evil/x" "is:pr"',
        "page": "2", "per_page": "2",
    }


def test_title_search_stops_at_github_limit(github):
    gh, _, responses = github
    response = httpx.Response(200, json={"total_count": 1200, "items": [issue()]})
    responses.append(response)
    assert asyncio.run(gh.search_issues("TUN 断网", title_only=True, page=200)) == ([ORIGINAL], False)
    assert response.request.url.params["q"] == 'repo:org/repo is:issue in:title "TUN" "断网"'
    assert asyncio.run(gh.search_issues("TUN", page=201)) == ([], False)


@pytest.mark.parametrize("item", [
    issue(repository_url="https://api.github.com/repos/org/another"), issue(repository_url=None),
    issue(number=False), issue(labels=[{}]), None,
])
def test_search_rejects_untrusted_results(github, item):
    gh, _, responses = github
    responses.append(httpx.Response(200, json={"total_count": 1, "items": [item]}))
    with pytest.raises(GitHubError):
        asyncio.run(gh.search_issues("TUN"))


def test_list_comments(github):
    gh, requests, responses = github
    other_url = COMMENT_URL.replace("101", "105")
    response = httpx.Response(200, json=[comment(), comment(id=105, user=None, html_url=other_url)])
    responses.append(response)
    assert asyncio.run(gh.issue_comments(42, page=3, per_page=2)) == [
        IssueComment(101, "octocat", "补充", ORIGINAL.updated_at, COMMENT_URL),
        IssueComment(105, "ghost", "补充", ORIGINAL.updated_at, other_url),
    ]
    assert requests == [("GET", None)]
    assert response.request.url.path == "/repos/org/repo/issues/42/comments"
    assert dict(response.request.url.params) == {"page": "3", "per_page": "2"}


def test_post_comment_to_verified_issue(github):
    gh, requests, responses = github
    check = httpx.Response(200, json=issue())
    post = httpx.Response(201, json=comment())
    responses.extend([check, post])
    assert asyncio.run(gh.add_comment(42, "补充")) == COMMENT_URL
    assert requests == [("GET", None), ("POST", {"body": "补充"})]
    assert check.request.url == ISSUE_URL
    assert post.request.url == f"{ISSUE_URL}/comments"


def test_no_comment_on_pull_request(github):
    gh, requests, responses = github
    responses.append(httpx.Response(200, json=issue(pull_request={})))
    with pytest.raises(GitHubError):
        asyncio.run(gh.add_comment(42, "补充"))
    assert requests == [("GET", None)]


@pytest.mark.parametrize("invalid", [
    comment(issue_url=ISSUE_URL.replace("42", "43")), comment(html_url=COMMENT_URL.replace("org/", "other/")),
    comment(id=102), comment(body=None),
])
def test_reject_wrong_comment(github, invalid):
    gh, _, responses = github
    responses.extend([httpx.Response(200, json=[invalid]), httpx.Response(200, json=issue()), httpx.Response(201, json=invalid)])
    with pytest.raises(GitHubError):
        asyncio.run(gh.issue_comments(42))
    with pytest.raises(GitHubError):
        asyncio.run(gh.add_comment(42, "补充"))


@pytest.mark.parametrize(("old", "new"), [("open", "closed"), ("closed", "open")])
def test_patch_only_state(github, old, new):
    gh, requests, responses = github
    patch = httpx.Response(200, json=issue(state=new))
    responses.extend([httpx.Response(200, json=issue(state=old)), patch])
    asyncio.run(gh.set_issue_state(replace(ORIGINAL, state=old), new))
    assert patch.request.url == ISSUE_URL
    assert requests == [("GET", None), ("PATCH", {"state": new})]


@pytest.mark.parametrize("remote", [issue(updated_at="v2"), issue(state="open"), issue(comments=1)])
def test_state_conflict_prevents_patch(github, remote):
    gh, requests, responses = github
    responses.append(httpx.Response(200, json=remote))
    with pytest.raises(IssueConflict):
        asyncio.run(gh.set_issue_state(ORIGINAL, "open"))
    assert requests == [("GET", None)]


@pytest.mark.parametrize("result", [issue(), issue(state="open", number=43), issue(state="open", pull_request={})])
def test_state_patch_checks_result(github, result):
    gh, _, responses = github
    responses.extend([httpx.Response(200, json=issue()), httpx.Response(200, json=result)])
    with pytest.raises(GitHubError):
        asyncio.run(gh.set_issue_state(ORIGINAL, "open"))


@pytest.mark.parametrize(("method", "args", "check_issue"), [
    ("search_issues", ("TUN",), False), ("issue_comments", (42,), False),
    ("add_comment", (42, "补充"), True), ("set_issue_state", (ORIGINAL, "open"), True),
])
def test_no_redirects(github, method, args, check_issue):
    gh, _, responses = github
    if check_issue:
        responses.append(httpx.Response(200, json=issue()))
    responses.append(httpx.Response(307, headers={"Location": "https://api.github.com/repos/other/repo/issues/42"}))
    with pytest.raises(GitHubError):
        asyncio.run(getattr(gh, method)(*args))


@pytest.mark.parametrize(("status", "headers", "delay"), [
    (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1050"}, 50),
    (429, {"Retry-After": "45"}, 45), (429, {}, 60), (403, {}, None),
])
def test_polling_backoff(github, monkeypatch, status, headers, delay):
    gh, _, responses = github
    monkeypatch.setattr("huginn.github.time.time", lambda: 1000)
    for method in (gh.get_issue, gh.issue_comments):
        responses.append(httpx.Response(status, headers=headers))
        with pytest.raises(GitHubError) as error:
            asyncio.run(method(42))
        assert error.value.retry_after == delay
