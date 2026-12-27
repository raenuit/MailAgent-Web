"""内部进度事件。只传固定状态、计数和已注册的工具名。"""
from collections.abc import Callable
from dataclasses import dataclass
from typing import Literal

from mailagent_desktop.llm.usage import Tokens


@dataclass(frozen=True)
class AgentEvent:
    kind: Literal["agent_start", "turn_start", "tool_execution_start", "tool_execution_end",
                  "message_update", "turn_end", "agent_end"]
    turn: int
    tool_count: int
    tool: str | None = None
    status: str | None = None
    usage: Tokens | None = None
    requested: tuple[str, ...] = ()


Listener = Callable[[AgentEvent], None]
