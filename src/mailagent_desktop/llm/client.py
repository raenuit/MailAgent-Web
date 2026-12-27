"""真实和模拟客户端共享同一份异步调用约定。"""
from collections.abc import Awaitable, Callable
from typing import Literal, Protocol

from openai.types.chat import ChatCompletion, ChatCompletionMessageParam, ChatCompletionToolParam


DeltaHandler = Callable[[str], Awaitable[None]]


class ModelError(Exception):
    """只向调用方报告固定错误类别，避免暴露供应商返回的请求内容。"""

    def __init__(self, code: Literal["timeout", "network", "auth", "rate_limit",
                                    "provider", "invalid_response", "truncated"]):
        self.code = code
        super().__init__(code)


class ModelClient(Protocol):
    async def chat(self, messages: list[ChatCompletionMessageParam], *,
                   tools: list[ChatCompletionToolParam] | None = None,
                   max_tokens: int = 1024, on_delta: DeltaHandler | None = None) -> ChatCompletion: ...

    async def aclose(self) -> None: ...


def check_request(messages: list[ChatCompletionMessageParam], max_tokens: int) -> None:
    """工具调用和结果必须一一对应，避免发送被裁剪到一半的历史。"""
    if not messages or max_tokens <= 0:
        raise ValueError("消息不能为空，输出上限必须为正数")
    pending = set()
    for message in messages:
        if message["role"] == "tool":
            key = message["tool_call_id"]
            if key not in pending:
                raise ValueError("工具结果缺少对应请求或编号重复")
            pending.remove(key)
            continue
        if pending:
            raise ValueError("工具结果不完整")
        if message["role"] == "assistant":
            for call in message.get("tool_calls") or []:
                if not call["id"] or call["id"] in pending:
                    raise ValueError("工具请求编号缺失或重复")
                pending.add(call["id"])
    if pending:
        raise ValueError("工具结果不完整")
