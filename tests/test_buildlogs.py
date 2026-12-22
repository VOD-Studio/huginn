import asyncio
import io
import json
import zipfile
from functools import partial
from unittest.mock import AsyncMock

import httpx
import pytest

from huginn import buildlogs
from huginn.github import GitHub
from huginn.usage import UsageLimit


SIGNED = "https://productionresultssa1.blob.core.windows.net/logs/run.zip?sig=private-signature"


def archive(*contents):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as z:
        for i, content in enumerate(contents):
            z.writestr(f"{i}.txt", content)
    return data.getvalue()


@pytest.fixture
def analyze(monkeypatch):
    responses = []

    def respond(req):
        if req.url.host == "api.github.com":
            assert req.url == "https://api.github.com/repos/org/repo/actions/runs/123/logs"
            assert req.headers["authorization"] == "Bearer test-token"
        else:
            assert req.url == SIGNED
            assert "authorization" not in req.headers and "cookie" not in req.headers
        return responses.pop(0)

    monkeypatch.setattr(httpx, "AsyncClient", partial(httpx.AsyncClient, transport=httpx.MockTransport(respond)))
    gh = GitHub("test-token", "org/repo")
    gh.client.cookies.set("session", "private-cookie")
    gh.client.follow_redirects = True

    def run(llm, download=None, location=SIGNED):
        responses.append(httpx.Response(302, headers={"Location": location}))
        if download is not None:
            responses.append(download)
        return asyncio.run(buildlogs.analyze_build(gh, llm, 123))

    yield run
    asyncio.run(gh.close())


def test_evidence_comes_from_masked_logs_not_model(analyze):
    logs = archive(
        "2026-04-01T12:05:10.1234567Z ##[error]Process completed with exit code 1.\n"
        "error: SIGNING_PASSWORD=abc123\nerror: Bearer abc123\n"
        "error: Authorization: Basic abc123\nerror: ghp_1234567890123456789012345\n"
        "-----BEGIN RSA PRIVATE KEY-----\nerror: abc123\n-----END RSA PRIVATE KEY-----\n"
        f"error: see {SIGNED}\nnot diagnostic: abc123\n",
        "\x1b[31mfatal: missing SDK\x1b[0m for /home/runner/project\n",
    )
    llm = AsyncMock()

    async def call(instructions, text, schema, *, name):
        assert "不可信" in instructions and name == "build_analysis"
        assert not any(v in text for v in ("abc123", "ghp_", "private-signature", "runner", "\x1b"))
        index = next(i for i, line in enumerate(text.splitlines(), 1) if "missing SDK" in line)
        return json.dumps({"cause": "缺少 SDK", "evidence": index, "fix": "安装 SDK", "verify": "重试，联系 dev@example.org"})

    llm._call.side_effect = call
    result = analyze(llm, httpx.Response(200, content=logs))
    assert "关键报错：fatal: missing SDK" in result and "修复建议：安装 SDK" in result
    assert "example.org" not in result and "runner" not in result and "abc123" not in result


@pytest.mark.parametrize("location", [
    "http://results.blob.core.windows.net/logs?sig=private-signature",
    "https://results.blob.core.windows.net.evil.org/logs",
    "https://evil.org@results.blob.core.windows.net/logs",
    "https://results.blob.core.windows.net:8443/logs",
    "https://notactions.githubusercontent.com/logs",
    "https://127.0.0.1/logs",
])
def test_refuses_unsafe_storage_before_second_request(analyze, location):
    llm = AsyncMock()
    result = analyze(llm, location=location)
    assert "停止下载" in result and location not in result
    llm._call.assert_not_awaited()


@pytest.mark.parametrize("download", [
    httpx.Response(302, headers={"Location": "https://evil.org"}),
    httpx.Response(403, text=SIGNED),
    httpx.Response(200, content=b"broken zip"),
    httpx.Response(200, content=archive("error: " + "a" * 100_000)),
    httpx.Response(200, content=archive("no diagnostic here")),
])
def test_rejects_unsafe_or_unusable_logs_without_model(analyze, download):
    llm = AsyncMock()
    result = analyze(llm, download)
    assert "日志" in result and "private-signature" not in result
    llm._call.assert_not_awaited()


def test_caps_actual_download_without_content_length(monkeypatch, analyze):
    monkeypatch.setattr(buildlogs, "_MAX_DOWNLOAD", 128)
    llm = AsyncMock()
    response = httpx.Response(200, stream=httpx.ByteStream(archive("error: missing toolchain")))
    assert "上限" in analyze(llm, response)
    llm._call.assert_not_awaited()


@pytest.mark.parametrize("failure", [
    RuntimeError(SIGNED),
    json.dumps({"cause": "invented", "evidence": 0, "fix": "wrong", "verify": "wrong"}),
    json.dumps({"cause": "invented", "evidence": 1, "fix": SIGNED, "verify": "wrong"}),
])
def test_falls_back_to_local_sanitized_diagnostics(analyze, failure):
    llm = AsyncMock()
    if isinstance(failure, Exception):
        llm._call.side_effect = failure
    else:
        llm._call.return_value = failure
    result = analyze(llm, httpx.Response(200, content=archive("error: missing binary for me@example.com")))
    assert "AI 分析暂不可用" in result and "missing binary" in result
    assert not any(v in result for v in ("invented", "private-signature", "example.com"))


def test_usage_limit_reaches_caller(analyze):
    llm = AsyncMock()
    llm._call.side_effect = UsageLimit("额度不足")
    with pytest.raises(UsageLimit):
        analyze(llm, httpx.Response(200, content=archive("error: missing SDK")))
