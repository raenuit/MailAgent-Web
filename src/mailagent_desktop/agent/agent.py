"""每次问答创建一个 Agent，客户端由外层上下文管理。"""
import asyncio
from collections.abc import Awaitable, Callable
from copy import deepcopy

from openai.types.chat import ChatCompletionMessageParam, ChatCompletionMessageToolCall, ChatCompletionToolParam

from mailagent_desktop.llm.client import DeltaHandler, ModelClient

from .events import AgentEvent, Listener
from .loop import Answer, run_loop
from .tools import PreparedRead, ToolResult


class Agent:
    def __init__(self, model: ModelClient, tools: list[ChatCompletionToolParam],
                 execute: Callable[[ChatCompletionMessageToolCall], Awaitable[ToolResult | PreparedRead]], *,
                 parallel_reads: bool = True,
                 review: Callable[[str], str | None] | None = None,
                 accept_revision: Callable[[str, str], bool] | None = None,
                 on_delta: DeltaHandler | None = None,
                 check_access: Callable[[], Awaitable[None]] | None = None):
        self._task: asyncio.Task | None = None
        self._cancelled = False
        self.review = review
        self.accept_revision = accept_revision
        self.on_delta = on_delta
        self.check_access = check_access
        self.model = model
        self.tools = deepcopy(tools)
        self.names = {tool["function"]["name"] for tool in tools}
        self.execute = execute
        self.parallel_reads = parallel_reads
        self.messages: list[ChatCompletionMessageParam] = []
        self.protected_batches: set[int] = set()
        self.seq_by_index: list[int | None] = []
        self.sticky_cleared_indices: set[int] = set()
        self.cleared_seqs: set[int] = set()
        self.cleared_tool_ids: set[str] = set()
        self.last_prompt_tokens: int | None = None
        self.turn_items: list[dict] = []
        self.initial_len: int = 0
        self.turn = self.tool_count = 0
        self.status = "new"
        self._listeners: list[Listener] = []

    def cancel(self):
        """由同一事件循环中的控制方调用。只取消本次运行。"""
        if self.status == "running" and not self._cancelled:
            self._cancelled = True
            if self._task is not None and self._task is not asyncio.current_task():
                self._task.cancel()

    async def checkpoint(self):
        # 即使模型或工具立刻返回，也给取消请求一次调度机会。
        await asyncio.sleep(0)
        if self._cancelled:
            raise asyncio.CancelledError

    def subscribe(self, listener: Listener) -> Callable[[], None]:
        self._listeners.append(listener)

        def unsubscribe():
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def emit(self, kind, *, tool=None, status=None, usage=None, requested=()):
        event = AgentEvent(kind, self.turn, self.tool_count, tool, status, usage, requested)
        for listener in tuple(self._listeners):
            try:
                listener(event)
            except Exception:
                # 进度显示失败不能中断执行或造成重复调用。
                if listener in self._listeners:
                    self._listeners.remove(listener)

    async def run(self, messages: list[ChatCompletionMessageParam], *,
                  item_seqs: list[int | None] | None = None,
                  sticky_indices: set[int] | None = None,
                  initial_prompt_tokens: int | None = None,
                  protected_indices: set[int] | None = None) -> Answer:
        if self.status != "new":
            raise RuntimeError("每次问答需要独立的 Agent")
        self.messages = deepcopy(messages)
        self.initial_len = len(self.messages)
        self.seq_by_index = list(item_seqs) if item_seqs is not None else [None] * len(self.messages)
        self.sticky_cleared_indices = set(sticky_indices or ())
        self.cleared_seqs.clear()
        self.cleared_tool_ids.clear()
        self.turn_items.clear()
        self.last_prompt_tokens = initial_prompt_tokens
        for idx in (protected_indices or ()):
            if 0 <= idx < len(self.messages):
                self.protected_batches.add(id(self.messages[idx]))
        self.status = "running"
        self._task = asyncio.current_task()
        try:
            self.emit("agent_start")
            answer = await run_loop(self)
            await self.checkpoint()
            self.status = answer.status
            return answer
        except asyncio.CancelledError:
            self.status = "cancelled"
            raise
        except Exception:
            self.status = "error"
            raise
        finally:
            self._task = None
            self.emit("agent_end", status=self.status)
            self._listeners.clear()
            self.messages.clear()
            self.protected_batches.clear()
