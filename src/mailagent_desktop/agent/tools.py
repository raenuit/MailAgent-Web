"""工具描述和返回值。只把 content 回传模型，details 保留在应用中。"""
from collections.abc import Callable
from dataclasses import dataclass

from openai.types.chat import ChatCompletionToolMessageParam, ChatCompletionToolParam
from pydantic import BaseModel


class ToolError(Exception):
    """可以提示模型更正的调用错误，不包含原始入参。"""


@dataclass(frozen=True)
class ToolResult:
    content: str
    details: dict
    retain_batch: bool = False  # 本地裁剪策略，不进入模型消息

    def as_message(self, call_id: str) -> ChatCompletionToolMessageParam:
        return {"role": "tool", "tool_call_id": call_id, "content": self.content}


@dataclass(frozen=True)
class PreparedRead:
    """数据库读取已结束。按申请顺序登记来源、分配预算和生成展示信息。"""
    finish: Callable[[], ToolResult]


def function_spec(name: str, description: str, arguments: type[BaseModel]) -> ChatCompletionToolParam:
    return {"type": "function", "function": {
        "name": name, "description": description, "parameters": arguments.model_json_schema(),
    }}
