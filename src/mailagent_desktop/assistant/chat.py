"""一次网页问答的实时进度、用量汇总与停止控制（瘦身 MCP 版）。"""
import asyncio
from copy import deepcopy
import secrets

from mailagent_desktop.agent.agent import Agent
from mailagent_desktop.agent.events import AgentEvent
from mailagent_desktop.llm.usage import Tokens, report


class ChatRun:
    def __init__(self):
        self.id = secrets.token_hex(16)
        self.queue = asyncio.Queue()
        self.agent: Agent | None = None
        self.task: asyncio.Task | None = None
        self.stopping = False
        self.errors = 0
        self.tool_successes = 0
        self.draft_saved = False
        self.pending_activity = None
        self.sources: list[dict] = []
        self.drafts: list[dict] = []
        self.coverage = {}
        self.turn_id = None
        self.compression_calls = 0
        self.phases: list[str] = []
        self.rounds = []
        self._main_index = 0
        self.token_calls: list[Tokens | None] = []

    def cancel(self):
        if self.stopping or not self.task or self.task.done():
            return
        self.stopping = True
        if self.agent and self.agent.status == "running":
            self.agent.cancel()
        else:
            self.task.cancel()

    def emit(self, event, **data):
        self.queue.put_nowait((event, data))

    def record_usage(self, usage, *, compression=False, phase="main"):
        if compression:
            self.compression_calls += 1
            phase = "compression"
        index = self._main_index if phase == "main" else len(self.token_calls)
        self.token_calls.insert(index, usage)
        self.phases.insert(index, phase)
        self._publish_usage()

    def _publish_usage(self):
        groups = {}
        for kind in dict.fromkeys(self.phases):
            calls = [v for p, v in zip(self.phases, self.token_calls) if p == kind]
            subtotal = report(calls).totals
            groups[kind] = dict(count=len(calls), unknown=calls.count(None),
                                totals=subtotal.model_dump() if subtotal else None)
        self.emit("usage", rounds=deepcopy(self.rounds), compression_calls=self.compression_calls,
                  phases=self.phases.copy(), groups=groups, **report(self.token_calls).model_dump())

    def progress(self, event: AgentEvent):
        if event.kind == "turn_start":
            self.rounds.append(dict(turn=event.turn, requested=[], executed=[], batches=[], answer=False, finished=False))
            self._main_index = len(self.token_calls)
            revision = getattr(event, "status", None) == "revision"
            if revision:
                self.rounds[-1]["revision"] = True
            self.emit("progress", step="revision" if revision else "thinking", turn=event.turn)
        elif event.kind == "turn_end":
            self.rounds[-1]["requested"] = list(event.requested)
            self.rounds[-1]["finished"] = True
            self.record_usage(event.usage)
        elif event.kind == "message_update":
            self.rounds[-1]["answer"] = True
        elif event.kind == "tool_execution_start":
            self.rounds[-1]["executed"].append(event.tool or "未注册工具")
            self.emit("progress", step=event.tool or "checking", turn=event.turn)
        elif event.kind == "tool_execution_end":
            activity, self.pending_activity = self.pending_activity, None
            if event.status == "error":
                self.errors += 1
                self.emit("progress", step="tool_error", turn=event.turn)
            else:
                self.tool_successes += 1
                if activity:
                    self.emit("activity", **activity)
