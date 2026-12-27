"""一次网页问答的进度、范围与原信。模型返回的文本不参与生成链接。"""
import asyncio
from copy import deepcopy
import secrets

from mailagent_desktop.agent.agent import Agent
from mailagent_desktop.agent.events import AgentEvent
from mailagent_desktop.emails.repository import source_rows

from mailagent_desktop.llm.usage import Tokens, report

from .batch import BatchBudget, MAX_BATCH_CONCURRENCY
from .history import source_card


class ChatRun:
    def __init__(self, *, batch_slots: asyncio.Semaphore | None = None,
                 batch_concurrency: int = MAX_BATCH_CONCURRENCY):
        # 独立脚本没有应用级信号量时不启用批量分析，不能为每个任务单开并发池。
        self.batch_budget = (BatchBudget(batch_slots, concurrency=batch_concurrency)
                             if batch_slots is not None else None)
        self.id = secrets.token_hex(16)
        self.queue = asyncio.Queue()
        self.agent: Agent | None = None
        self.task: asyncio.Task | None = None
        self.stopping = False
        self.errors = 0
        self.draft_saved = False
        self.drafts: dict[int, str] = {}
        self.batch_writing = False
        self.draft_proposal = None
        self.pending_activity = None
        self.analyses = []
        self.analysis_calls = []
        self._candidate_groups = {}
        self.coverage = {}
        self.sources = []
        self.cards = []
        self.answer_parts: list[str | int] | None = None
        self.turn_id = None
        self.compression_calls = 0
        self.phases: list[str] = []
        self.rounds = []
        self._main_index = 0
        self.token_calls: list[Tokens | None] = []

    def candidate_group(self, candidates):
        # 只对本轮有效。引用不同、排序不同也可识别同一集合，不导出实际邮件 ID。
        group = frozenset((s.account_id, s.email_id, s.uid_validity) for s in candidates)
        return self._candidate_groups.setdefault(group, len(self._candidate_groups) + 1)

    @property
    def failed_tools(self):
        return not self.batch_writing and not self.draft_saved and not self.draft_proposal and self.errors > 0 and not self.coverage["searches"] and not self.coverage["read"]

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

    def start_batch(self, phase):
        # 主循环等待整个工具结束，期间没有主请求插入。按派发顺序预留用量位置。
        index = len(self.token_calls)
        self.token_calls.append(None)
        self.phases.append(phase)
        if self.rounds:
            self.rounds[-1]["batches"].append(phase)
        return index

    def finish_batch(self, index, usage):
        self.token_calls[index] = usage
        self._publish_usage()

    def record_usage(self, usage, *, compression=False, phase="main"):
        if compression:
            self.compression_calls += 1
            phase = "compression"
        # turn_end 在工具执行后才触发，主请求要排在由它触发的批量请求之前。
        index = self._main_index if phase == "main" else len(self.token_calls)
        if phase == "body" and self.rounds:
            self.rounds[-1]["batches"].append(phase)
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
        self.emit("usage", rounds=deepcopy(self.rounds), compression_calls=self.compression_calls, phases=self.phases.copy(),
                  groups=groups, **report(self.token_calls).model_dump())

    def record_draft(self, draft_id, version, **_):
        self.draft_saved = True
        ordinal = next((n for n, key in self.drafts.items() if key == draft_id), len(self.drafts) + 1)
        self.drafts[ordinal] = draft_id
        self.emit("draft_saved", ordinal=ordinal, draft_id=draft_id, version=version)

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
            # 并发读在主循环按序登记活动。登记与结束事件之间没有等待点。
            activity, self.pending_activity = self.pending_activity, None
            if event.status == "error":
                self.errors += 1
                self.emit("progress", step="tool_error", turn=event.turn)
            elif activity:
                self.emit("activity", **activity)

    async def collect(self, sessions, scope):
        # 用同一读快照核对授权、当前收件箱版本和账户。只传本机展示所需字段。
        async with sessions() as db:
            await scope.verify(db)
            visible = scope.listed | scope.read | set(scope.selected)
            rows = await source_rows(db, [scope.sources[ref].email_id for ref in visible])
        verified = {}
        for ref, source in scope.sources.items():
            if ref not in visible:
                continue
            row = rows.get(source.email_id)
            if not row or row.ref != ref or (
                row.email_account_id, row.uid_validity
            ) != (source.account_id, source.uid_validity):
                continue
            verified[ref] = dict(**source_card(row), read=ref in scope.read)
        self.sources = [item for ref, item in verified.items() if ref in scope.listed]
        self.sources.sort(key=lambda item: not item["read"])
        self.cards = [verified.get(ref) for ref in scope.selected]
        self.coverage = dict(excluded=len(scope.excluded_ids), listed=len(scope.listed),
                             read=len(scope.read), errors=self.errors, searches=list(scope.searches.values()),
                             unavailable=len(scope.listed) - len(self.sources))
        if self.rounds:
            skipped = sum(max(0, len(r["requested"]) - len(r["executed"])) for r in self.rounds)
            if skipped:
                self.coverage["skipped_tools"] = skipped
        if self.analysis_calls:
            self.coverage["analysis_calls"] = self.analysis_calls
        if self.analyses:
            self.coverage["analyses"] = self.analyses
            if self.batch_budget and self.batch_budget.peak:
                self.coverage["batch_peak"] = self.batch_budget.peak
