import pytest
from openai.types.chat import ChatCompletion

from mailagent_desktop.agent.agent import Agent
from mailagent_desktop.agent.hooks import (
    ALLOW,
    HookRegistry,
    PostToolHook,
    PreToolHook,
    StopHook,
    block,
    deny,
)
from mailagent_desktop.agent.loop import MAX_TURNS
from mailagent_desktop.agent.tools import ToolResult
from mailagent_desktop.assistant.hooks import build_mail_hooks
from mailagent_desktop.assistant.tools.load_skill import SkillSession
from mailagent_desktop.llm.mock import MockModelClient
from mailagent_desktop.skills import SkillRegistry

pytestmark = pytest.mark.anyio
SPECS = [
    {"type": "function", "function": {"name": "alpha"}},
    {"type": "function", "function": {"name": "beta"}},
]
MESSAGES = [{"role": "user", "content": "hi"}]


def reply(*names, text=None):
    calls = [{"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": "{}"}}
             for i, name in enumerate(names)]
    return ChatCompletion.model_validate({
        "id": "mock", "model": "mock", "object": "chat.completion", "created": 1,
        "choices": [{"index": 0, "finish_reason": "tool_calls" if calls else "stop",
                     "message": {"role": "assistant", "content": text, "tool_calls": calls or None}}],
    })


async def test_pre_tool_deny_skips_execute_and_guides_model():
    executed = []
    post_events = []

    async def execute(call):
        executed.append(call.function.name)
        return ToolResult("ok", {})

    hooks = HookRegistry(
        pre_tool=[
            PreToolHook(
                name="block_alpha",
                matcher="alpha",
                handler=lambda _call: deny("不能用 alpha，请改用 beta"),
            ),
        ],
        post_tool=[
            PostToolHook(
                name="record",
                matcher="*",
                handler=lambda call, _res, status: post_events.append((call.function.name, status)),
            ),
        ],
    )
    client = MockModelClient(reply("alpha"), reply("beta"), reply(text="完成"))
    answer = await Agent(client, SPECS, execute, hooks=hooks).run(MESSAGES)

    assert answer.text == "完成"
    assert executed == ["beta"]
    assert post_events == [("alpha", "error"), ("beta", "done")]
    assert "请改用 beta" in client.requests[1]["messages"][-1]["content"]


async def test_pre_tool_matcher_and_stop_first_block_wins():
    seen_stop = []

    def stop_first(text, active):
        seen_stop.append(("first", text, active))
        if "draft" in text:
            return block("补齐引用后再交卷", accept=lambda _old, new: "fixed" in new)
        return ALLOW

    def stop_second(text, active):
        seen_stop.append(("second", text, active))
        return block("不应触发")

    hooks = HookRegistry(
        stop=[
            StopHook(name="first", handler=stop_first),
            StopHook(name="second", handler=stop_second),
        ],
    )
    client = MockModelClient(reply(text="draft"), reply(text="fixed answer"))
    answer = await Agent(client, SPECS, lambda _c: None, hooks=hooks).run(MESSAGES)

    assert answer.text == "fixed answer"
    assert answer.model_requests == 2
    assert seen_stop == [("first", "draft", False)]
    assert client.requests[1]["messages"][-1]["content"] == "补齐引用后再交卷"


async def test_stop_rejects_bad_revision_and_keeps_original():
    hooks = HookRegistry(
        stop=[
            StopHook(
                name="strict",
                handler=lambda _text, _active: block("请保留原文", accept=lambda old, new: old in new),
            ),
        ],
    )
    client = MockModelClient(reply(text="原稿"), reply(text="改坏了"))
    answer = await Agent(client, SPECS, lambda _c: None, hooks=hooks).run(MESSAGES)

    assert answer.text == "原稿"
    assert answer.model_requests == 2


async def test_stop_does_not_run_on_final_turn():
    called = []

    def always_block(text, active):
        called.append((text, active))
        return block("再改一次")

    hooks = HookRegistry(stop=[StopHook(name="block", handler=always_block)])
    client = MockModelClient(*[reply("alpha")] * (MAX_TURNS - 1), reply(text="收尾"))

    async def execute(_call):
        return ToolResult("ok", {})

    answer = await Agent(client, SPECS, execute, hooks=hooks).run(MESSAGES)
    assert answer.text == "收尾"
    assert called == []


async def test_build_mail_hooks_skill_gate_and_draft_exemptions():
    class DummyScope:
        listed = set()
        read = set()

        async def check_access(self):
            return None

    skill_session = SkillSession(SkillRegistry([]))
    hooks = build_mail_hooks(scope=DummyScope(), skill_session=skill_session, drafts=object())

    def make_call(name):
        return reply(name).choices[0].message.tool_calls[0]

    assert (await hooks.run_pre_tool(make_call("search_mail"))).action == "allow"
    assert (await hooks.run_pre_tool(make_call("save_draft"))).action == "allow"
    assert (await hooks.run_pre_tool(make_call("analyze_emails"))).action == "allow"
    denied = await hooks.run_pre_tool(make_call("calculate"))
    assert denied.action == "allow"  # 未处于 writing/batch 模式
    strict_hooks = build_mail_hooks(scope=DummyScope(), skill_session=skill_session, writing=object())
    assert (await strict_hooks.run_pre_tool(make_call("calculate"))).action == "deny"
    assert (await strict_hooks.run_pre_tool(make_call("save_draft"))).action == "deny"
