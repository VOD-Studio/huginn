import asyncio
from dataclasses import replace
from types import SimpleNamespace as Obj

import pytest

from huginn.web import cited_answer


def result(url="https://developer.huawei.com/doc", status="completed"):
    text = "资料说明见[官方]。"
    ref = Obj(type="url_citation", url=url, start_index=text.index("["), end_index=text.index("]") + 1)
    return Obj(status="completed", output=[
        Obj(type="web_search_call", status=status),
        Obj(type="message", content=[Obj(type="output_text", text=text, annotations=[ref])]),
    ], usage={"input_tokens": 8, "output_tokens": 7})


@pytest.mark.parametrize("url", ["https://127.0.0.1/private", "https://user:pw@example.com/", "file:///home", "https://x.test/?token=abcd"])
def test_no_untrusted_search_links(url):
    answer = cited_answer(result(url))
    assert url not in answer and "资料说明" not in answer
    assert "资料说明" not in cited_answer(result(status="failed"))


def test_web_uses_only_explicit_query_and_returns_real_citation(chat):
    async def run():
        async with chat.app:
            chat.bot.llm.cfg = replace(chat.bot.cfg, web_model="search-model")
            await chat.send("/remember 设备 MyDevice")
            await chat.send("之前的私人问题")
            await chat.send("/web https://site.test/abc?key=123")
            assert chat.create.await_count == 1 and "未发送" in chat.sent[-1]["text"]
            chat.create.return_value = result()
            await chat.send("/panel")
            await chat.click(data="ui:web")
            await chat.send("鸿蒙文档", reply=chat.messages[-1]["message_id"])
            request = chat.create.await_args.kwargs
            assert request["input"] == "鸿蒙文档" and "MyDevice" not in str(request)
            assert request["model"] == "search-model" and request["tool_choice"] == "required"
            assert [tool["type"] for tool in request["tools"]] == ["web_search"]
            answer = chat.sent[-1]["text"]
            assert "资料说明见[1]" in answer and "[1] https://developer.huawei.com/doc" in answer
            assert "15" in chat.bot.usage.report(42, "today")
    asyncio.run(run())


def test_route_simple_complex_followup_and_images_and_meter_actual_model(chat):
    async def run():
        async with chat.app:
            llm = chat.bot.llm
            llm.cfg = replace(chat.bot.cfg, model="deep", fast_model="small")
            chat.bot.usage.prices = {"small": {"input": 1, "output": 1}, "deep": {"input": 2, "output": 2}}
            chat.create.return_value.usage = {"input_tokens": 10, "output_tokens": 10}
            await chat.send("早上好")
            assert chat.create.await_args.kwargs["model"] == "small"
            await chat.send("帮我分析崩溃日志")
            await chat.send("再说详细点")
            assert [call.kwargs["model"] for call in chat.create.await_args_list] == ["small", "deep", "deep"]
            assert "$0.0001 USD" in chat.bot.usage.report(42, "today")
            await llm.chat([], "这是啥", images=["data:image/jpeg;base64,YQ=="])
            assert chat.create.await_args.kwargs["model"] == "deep"
            await llm.chat([("图片", "解答", ["image"])], "继续")
            assert chat.create.await_args.kwargs["model"] == "deep"
    asyncio.run(run())


def test_local_yaml_tools_caption_and_reply(chat):
    async def run():
        async with chat.app:
            doc = {"file_id": "yaml", "file_unique_id": "cfg", "file_name": "profile.yaml"}
            chat.results["yaml.jpg"] = b'mixed-port: "7890"\nrules: ["DOMAIN-SUFFIX,example.org,DIRECT"]\n'
            await chat.send(None, -22, caption="/repair", document=doc)
            assert not chat.calls["getFile"]
            await chat.send(None, caption="/repair", document=doc)
            sent = chat.calls["sendDocument"][-1]
            assert sent.parameters["protect_content"] and sent.parameters["chat_id"] == 42
            assert b"mixed-port: 7890" in next(iter(sent.multipart_data.values()))[1]
            reply = {"message_id": 7, "date": 1, "chat": {"id": 42, "type": "private"}, "document": doc}
            await chat.send("/match a.example.org", reply_to_message=reply)
            assert "DOMAIN-SUFFIX" in chat.sent[-1]["text"] and "DIRECT" in chat.sent[-1]["text"]
            chat.create.assert_not_awaited()
    asyncio.run(run())


@pytest.mark.parametrize("chat", ["44"], indirect=True)
def test_actions_subscriptions_are_private_and_role_limited(chat):
    async def run():
        async with chat.app:
            chat.bot.github = Obj(repo=chat.bot.cfg.github_repo)
            await chat.send("/builds on", user=44)
            await chat.send("/artifacts on", group=-102, user=44)
            assert not chat.sent
            await chat.send("/panel", user=44)
            panel = chat.messages[-1]
            await chat.click(panel, user=44, data="ui:builds:on")
            assert chat.messages[-1] is panel
            await chat.click(panel, user=44, data="ui:artifacts:on")
            assert "已开启" in chat.sent[-1]["text"]
            await chat.send("/builds on")
            assert "AI" in chat.sent[-1]["text"] and "已开启" in chat.sent[-1]["text"]
            await chat.send("/builds off")
            assert "已关闭" in chat.sent[-1]["text"]
    asyncio.run(run())
