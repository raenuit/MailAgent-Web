import json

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
from mailagent_desktop.assistant.mcp_client import CALL_TOOL_NAME
from mailagent_desktop.assistant.mcp_service import build_mcp_hooks
from mailagent_desktop.llm.mock import MockModelClient
from mcp_helpers import make_fake_bridge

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


def _tool_call(name: str, payload: dict | str):
    args = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    return ChatCompletion.model_validate({
        "id": "mock", "model": "mock", "object": "chat.completion", "created": 1,
        "choices": [{"index": 0, "finish_reason": "tool_calls",
                     "message": {"role": "assistant", "content": None,
                                 "tool_calls": [{"id": "c0", "type": "function",
                                                 "function": {"name": name, "arguments": args}}]}}],
    }).choices[0].message.tool_calls[0]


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


async def test_mcp_draft_secret_guard_blocks_credentials_only():
    hooks = build_mcp_hooks(make_fake_bridge())
    bad_auth = _tool_call("save_draft", {"subject": "授权", "body": "我的授权码是 abcd1234efgh"})
    bad_wrapped = _tool_call(CALL_TOOL_NAME, {
        "name": "save_draft",
        "arguments": {"subject": "sk-1234567890abcdef", "body": "附件见下"},
    })
    normal = _tool_call("save_draft", {"subject": "密码问题", "body": "请问密码如何重置？不要忘记更新"})

    assert (await hooks.run_pre_tool(bad_auth)).action == "deny"
    assert (await hooks.run_pre_tool(bad_wrapped)).action == "deny"
    assert (await hooks.run_pre_tool(normal)).action == "allow"


async def test_mcp_reply_requires_read_mail_respects_prior_state():
    bridge = make_fake_bridge()
    call_new = _tool_call("save_draft", {"subject": "回复", "body": "好的", "in_reply_to": "<m1@test>"})
    unread_hooks = build_mcp_hooks(bridge)
    assert (await unread_hooks.run_pre_tool(call_new)).action == "deny"

    prior_hooks = build_mcp_hooks(bridge, prior_has_read_content=True)
    assert (await prior_hooks.run_pre_tool(call_new)).action == "allow"


@pytest.mark.parametrize("text, should_block", [
    ("已为您发送回复给 HR。", True),
    ("邮件已成功发送。", True),
    ("我已将邮件发送给对方。", True),
    ("草稿已保存到本机，尚未发送。", False),
    ("无法替您发送邮件。", False),
    ("HR 已发送面试邀请，请注意查收。", False),
    ("对方邮件已发出。", False),
    ("若邮件已发出请忽略。", False),
    ("确认是否已发送？", False),
])
async def test_no_fake_send_stop_hook(text, should_block):
    hooks = build_mcp_hooks(make_fake_bridge())
    save_call = _tool_call("save_draft", {"subject": "主题", "body": "正文"})
    await hooks.run_post_tool(save_call, ToolResult("{}", {"draft_saved": True}), "done")
    decision = await hooks.run_stop(text, stop_hook_active=False)
    assert (decision.action == "block") is should_block
    if should_block:
        assert decision.accept is not None
        assert decision.accept(text, "草稿已保存到本机，尚未发送。")
        assert not decision.accept(text, "已为您发送。")
    assert (await hooks.run_stop(text, stop_hook_active=True)).action == "allow"


@pytest.mark.parametrize("text, should_block", [
    ("草稿已保存到本机，请核对。", True),
    ("已为您保存草稿。", True),
    ("保存草稿成功。", True),
    ("本次未保存草稿。", False),
    ("草稿保存失败，请重试。", False),
    ("之前的草稿已保存。", False),
    ("若草稿已保存请忽略。", False),
])
async def test_no_fake_draft_saved_stop_hook(text, should_block):
    hooks = build_mcp_hooks(make_fake_bridge())
    decision = await hooks.run_stop(text, stop_hook_active=False)
    assert (decision.action == "block") is should_block
    assert (await hooks.run_stop(text, stop_hook_active=True)).action == "allow"

    save_call = _tool_call("save_draft", {"subject": "主题", "body": "正文"})
    await hooks.run_post_tool(save_call, ToolResult("{}", {"draft_saved": True}), "done")
    assert (await hooks.run_stop("草稿已保存到本机，请核对。", stop_hook_active=False)).action == "allow"


async def test_mcp_search_dedup_only_blocks_succeeded_repeats():
    hooks = build_mcp_hooks(make_fake_bridge())
    first = _tool_call("list_emails_metadata", {"account_name": "qq", "subject": "发票"})
    wrapped = _tool_call(CALL_TOOL_NAME, {
        "name": "list_emails_metadata",
        "arguments": {"subject": "发票", "account_name": "qq"},
    })
    different = _tool_call("list_emails_metadata", {"account_name": "qq", "subject": "发票", "page": 2})

    assert (await hooks.run_pre_tool(first)).action == "allow"
    await hooks.run_post_tool(first, ToolResult("err", {}), "error")
    assert (await hooks.run_pre_tool(wrapped)).action == "allow"

    await hooks.run_post_tool(first, ToolResult("{}", {}), "done")
    assert (await hooks.run_pre_tool(wrapped)).action == "deny"
    assert (await hooks.run_pre_tool(different)).action == "allow"
