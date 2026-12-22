import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from huginn.crash import _parse, _sources
from huginn.logs import MAX_LOG_BYTES


def document(name="fault.crash", **fields):
    return {"file_id": "crash", "file_unique_id": "unique-crash", "file_name": name,
            "mime_type": "application/octet-stream", **fields}


def analysis(**changes):
    data = {"cause": "可能是异常输入", "advice": "检查复现步骤", "evidence": [1], **changes}
    return SimpleNamespace(status="completed", output_text=json.dumps(data))


def test_inline_stack_matches_repo_locally_and_never_sends_dump(chat):
    def tree(request):
        assert request.method == "GET"
        assert str(request.url) == "https://api.github.com/repos/org/project/git/trees/HEAD?recursive=1"
        return httpx.Response(200, json={"truncated": False, "tree": [
            {"type": "blob", "path": "entry/src/pages/Index.ets"},
            {"type": "blob", "path": "library/src/pages/Index.ets"},
        ]})

    async def run():
        async with chat.app, httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(tree)) as client:
            chat.bot.github = SimpleNamespace(repo="org/project", client=client)
            chat.create.return_value = analysis(evidence=[1, 2])
            await chat.send("/crash TypeError: private-message\nat render (/home/private-user/entry/src/pages/Index.ets:37:8)\n"
                            "password=private-value\nAuthorization: Bearer private-token\nhttps://private.site/Fake.ts:7\n"
                            "at ghp_abcdefghijklmnopqrstuvwxyz (/home/private-user/Test.js:2:3)")
            params = chat.create.await_args.kwargs
            assert "tools" not in params
            answer = chat.sent[-1]["text"]
            for value in (params["input"], answer):
                assert "TypeError" in value and "Index.ets:37:8" in value
                assert not any(secret in value for secret in ("private", "Fake.ts", "ghp_", "/home"))
            assert "可能是异常输入" in answer and "[1]、[2]" in answer
            assert "https://github.com/org/project/blob/HEAD/entry/src/pages/Index.ets#L37" in answer
            assert "library" not in answer and "未核实版本" in answer
            assert chat.bot.store.get_draft(1) is None

    asyncio.run(run())


def test_private_ips_selects_only_triggered_thread(chat):
    async def run():
        report = {
            "exception": {"type": "EXC_BAD_ACCESS", "signal": "SIGSEGV"},
            "threads": [{"frames": [{"symbol": "innocent"}]},
                        {"triggered": True, "frames": [{"symbol": "readCache", "imageIndex": 0, "imageOffset": 32}]}],
            "usedImages": [{"name": "Ark", "path": "/Users/private/Ark"}],
        }
        chat.results["test.jpg"] = ('{"incident":"private"}\n' + json.dumps(report)).encode()
        chat.create.return_value = analysis()
        async with chat.app:
            await chat.send(None, document=document("report.IPS", mime_type="application/json"))
            material = chat.create.await_args.kwargs["input"]
            assert "EXC_BAD_ACCESS" in material and "Ark+0x20 readCache" in material
            assert "innocent" not in material and "private" not in material

    asyncio.run(run())


def test_group_crash_needs_command_and_rejects_invented_evidence(chat):
    async def run():
        chat.results["test.jpg"] = b"Reason:Signal:SIGABRT\n#00 pc 0000cafe /system/lib64/libc.so(abort+1)"
        chat.create.return_value = analysis(evidence=[99], cause="invented")
        async with chat.app:
            await chat.send(None, group=-100, topic=7, document=document())
            assert not chat.calls["getFile"]
            await chat.send(None, group=-100, topic=7, document=document("report.log"), caption="/crash")
            answer = chat.sent[-1]
            assert int(answer["message_thread_id"]) == 7
            assert "SIGABRT" in answer["text"] and "pc 0000cafe libc.so" in answer["text"]
            assert "invented" not in answer["text"] and "暂时无法" in answer["text"]
            assert "/system" not in chat.create.await_args.kwargs["input"]

    asyncio.run(run())


@pytest.mark.parametrize("content", [b"\x00binary", b"just general logs", b"x" * (MAX_LOG_BYTES + 1)])
def test_unsupported_material_stays_local(chat, content):
    async def run():
        chat.results["test.jpg"] = content
        async with chat.app:
            await chat.send(None, document=document())
            assert "日志" in chat.sent[-1]["text"]
            chat.create.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("frames,expected", [
    ("at com.example.Service.run(Service.java:49)", "run Service.java:49"),
    ("at start (entry|entry|1.0.0|src/main/ets/Entry.ets:32:7)", "start Entry.ets:32:7"),
    (r"at call (C:\Users\private\app.js:4:6)", "call app.js:4:6"),
    ('  File "/Users/private/test.py", line 30, in start', "test.py:30"),
    ("0  App  0x00002345 someFunction + 52", "App someFunction+52"),
    ('{"exception":{"frames":[{"file":"/private/Index.ets","line":16,"column":9}]}}', "Index.ets:16:9"),
])
def test_frame_formats_strip_build_directories(frames, expected):
    assert [e.label for e in _parse(frames)] == [expected]


@pytest.mark.parametrize("truncated,paths", [(True, ["src/A.ts"]), (False, ["a/A.ts", "b/A.ts"])])
def test_ambiguous_or_incomplete_tree_cannot_prove_location(truncated, paths):
    def tree(request):
        return httpx.Response(200, json={"truncated": truncated, "tree": [{"type": "blob", "path": p} for p in paths]})

    async def run():
        async with httpx.AsyncClient(base_url="https://api.github.com", transport=httpx.MockTransport(tree)) as client:
            github = SimpleNamespace(client=client, repo="org/project")
            assert not await _sources(github, _parse("at run (A.ts:42:6)"))

    asyncio.run(run())
