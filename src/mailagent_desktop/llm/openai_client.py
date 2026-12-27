"""OpenAI Chat Completions 协议，普通回答和按索引组装的流式工具调用。"""
import asyncio
import json

import httpx
import openai
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam, ChatCompletionToolParam

from .client import DeltaHandler, ModelError, check_request


def _check_completion(result: ChatCompletion) -> None:
    """只校验执行所需的字段，返回值仍使用 SDK 原对象。"""
    choice = result.choices[0]
    if choice.finish_reason == "length":
        raise ModelError("truncated")
    message = choice.message
    calls = message.tool_calls or []
    if choice.finish_reason != ("tool_calls" if calls else "stop"):
        raise ModelError("invalid_response")
    if not calls and not (message.content or "").strip():
        raise ModelError("invalid_response")
    seen = set()
    for call in calls:
        if call.type != "function" or not call.id or call.id in seen or not call.function.name:
            raise ModelError("invalid_response")
        seen.add(call.id)
        if not isinstance(json.loads(call.function.arguments), dict):
            raise ModelError("invalid_response")


class OpenAIClient:
    def __init__(self, *, api_key: str, base_url: str, model: str,
                 timeout: float = 180, transport: httpx.AsyncBaseTransport | None = None):
        if not api_key.strip() or not model.strip() or not base_url.strip() or timeout <= 0:
            raise ValueError("模型密钥、地址、名称或超时无效")
        self._model = model
        self._timeout = timeout
        # 仅 DeepSeek 使用此扩展，其他兼容服务只收到标准参数。
        self._deepseek = base_url.rstrip("/") in {
            "https://api.deepseek.com", "https://api.deepseek.com/v1",
        }
        self._stream_usage = self._deepseek or base_url.rstrip("/") == "https://api.openai.com/v1"
        self._sdk = openai.AsyncOpenAI(
            api_key=api_key, base_url=base_url, max_retries=0, timeout=timeout,
            http_client=httpx.AsyncClient(transport=transport, follow_redirects=False),
        )

    async def chat(self, messages: list[ChatCompletionMessageParam], *,
                   tools: list[ChatCompletionToolParam] | None = None,
                   max_tokens: int = 1024, on_delta: DeltaHandler | None = None) -> ChatCompletion:
        check_request(messages, max_tokens)
        try:
            async with asyncio.timeout(self._timeout):
                params = dict(
                    model=self._model, messages=messages, max_tokens=max_tokens,
                    tools=tools or openai.omit,
                    extra_body={"thinking": {"type": "disabled"}} if self._deepseek else None,
                )
                if on_delta:
                    if self._stream_usage:
                        params["stream_options"] = {"include_usage": True}
                    stream = await self._sdk.chat.completions.create(**params, stream=True)
                    async with stream:
                        result = await _collect(stream, on_delta)
                else:
                    result = await self._sdk.chat.completions.create(**params)
            _check_completion(result)
            return result
        except (TimeoutError, openai.APITimeoutError):
            raise ModelError("timeout") from None
        except openai.APIConnectionError:
            raise ModelError("network") from None
        except openai.APIStatusError as exc:
            if exc.status_code in (401, 403):
                raise ModelError("auth") from None
            if exc.status_code == 429:
                raise ModelError("rate_limit") from None
            raise ModelError("provider") from None
        except httpx.HTTPError:
            raise ModelError("network") from None
        except (openai.APIError, ValueError, AttributeError, TypeError, KeyError, IndexError):
            raise ModelError("invalid_response") from None

    async def aclose(self) -> None:
        await self._sdk.close()


async def _collect(stream, on_delta: DeltaHandler) -> ChatCompletion:
    """只转发正文增量。工具可交错到达，完整收尾并通过 _check_completion 后才能执行。"""
    texts, calls = [], {}
    pending = []
    loop = asyncio.get_running_loop()
    flush_at = 0.0
    finish = None
    usage = None
    async for chunk in stream:
        # 部分服务随最后一段发送，其他服务另发一个空 choices 块。每个请求只取一次。
        if getattr(chunk, "usage", None) is not None:
            usage = chunk.usage
        if not chunk.choices:  # 用量块
            continue
        choice = chunk.choices[0]
        if finish or len(chunk.choices) != 1 or choice.index != 0:
            raise ModelError("invalid_response")
        for part in choice.delta.tool_calls or []:
            if part.index < 0 or part.type not in (None, "function"):
                raise ModelError("invalid_response")
            call = calls.setdefault(part.index, {"id": "", "type": "function",
                                                "function": {"name": "", "arguments": ""}})
            if part.id:
                if call["id"] and call["id"] != part.id:
                    raise ModelError("invalid_response")
                call["id"] = part.id
            if part.function:
                call["function"]["name"] += part.function.name or ""
                call["function"]["arguments"] += part.function.arguments or ""
        if choice.delta.content and not calls:
            texts.append(choice.delta.content)
            # 首段立即发送，后续合并相邻小块，避免每个字都触发一次授权查询。
            pending.append(choice.delta.content)
            if loop.time() >= flush_at:
                await on_delta("".join(pending))
                pending.clear()
                flush_at = loop.time() + 0.05
        finish = choice.finish_reason
    if not finish or sorted(calls) != list(range(len(calls))):
        raise ModelError("invalid_response")
    if finish == "stop" and pending and not calls:
        await on_delta("".join(pending))
    message = {"role": "assistant", "content": None if calls else "".join(texts),
               "tool_calls": [calls[i] for i in range(len(calls))] or None}
    return ChatCompletion.model_validate({
        "id": chunk.id, "object": "chat.completion", "created": chunk.created, "model": chunk.model,
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": usage,
    })
