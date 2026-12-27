"""离线回放 SDK 响应，独立记录每次请求。"""
from collections import deque
from copy import deepcopy

from openai.types.chat import ChatCompletion, ChatCompletionMessageParam, ChatCompletionToolParam

from .client import DeltaHandler, ModelError, check_request


class MockModelClient:
    def __init__(self, *responses: ChatCompletion | ModelError):
        self._responses = deque(responses)
        self.requests: list[dict] = []
        self.closed = False

    async def chat(self, messages: list[ChatCompletionMessageParam], *,
                   tools: list[ChatCompletionToolParam] | None = None,
                   max_tokens: int = 1024, on_delta: DeltaHandler | None = None) -> ChatCompletion:
        check_request(messages, max_tokens)
        if self.closed or not self._responses:
            raise RuntimeError("模拟客户端已关闭或没有更多预设响应")
        self.requests.append(deepcopy(dict(messages=messages, tools=tools, max_tokens=max_tokens)))
        response = self._responses.popleft()
        if isinstance(response, ModelError):
            raise response
        message = response.choices[0].message
        if on_delta and message.content and not message.tool_calls:
            await on_delta(message.content)
        return response

    async def aclose(self) -> None:
        self.closed = True
