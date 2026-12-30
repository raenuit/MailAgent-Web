"""单层模型循环。独立读操作并发取数，按模型申请顺序提交结果。"""
import asyncio
import json
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from mailagent_desktop.llm.client import ModelError
from mailagent_desktop.llm.usage import read_usage

from . import context
from .context import BudgetExceeded, OUTPUT_TOKENS, fit_context, message_bytes
from .tools import PreparedRead, ToolError, ToolResult

if TYPE_CHECKING:
    from .agent import Agent

MAX_TURNS = 12
MAX_TOOLS = 40
MAX_PARALLEL_READS = 4


@dataclass(frozen=True)
class Answer:
    text: str
    model_requests: int
    tool_calls: int
    status: Literal["done", "limit"]


def _independent_read(agent, call):
    name = call.function.name
    if not agent.parallel_reads or name not in agent.names:
        return False
    if agent.can_parallel is not None:
        return bool(agent.can_parallel(call))
    if name == "search_mail":
        # 续页依赖已有缓存及其淘汰顺序。无效参数仍交给工具按常规方式报错。
        try:
            args = json.loads(call.function.arguments)
        except (ValueError, RecursionError):
            return False
        return isinstance(args, dict) and "cursor" not in args
    return name == "read_mail"


def _groups(agent, calls):
    pending = []
    for call in calls:
        if _independent_read(agent, call):
            pending.append(call)
            if len(pending) == MAX_PARALLEL_READS:
                yield pending
                pending = []
        else:
            if pending:
                yield pending
                pending = []
            yield [call]
    if pending:
        yield pending


async def _invoke(agent, call):
    await agent.checkpoint()
    try:
        if call.function.name not in agent.names:
            raise ToolError("未知工具，请使用已提供的工具")
        decision = await agent.hooks.run_pre_tool(call)
        if decision.action == "deny":
            raise ToolError(decision.reason or "当前工具调用被拦截")
        result = await agent.execute(call)
    except ToolError as exc:
        result = exc
    await agent.checkpoint()
    await agent.hooks.verify_access()
    return result


async def _fetch(agent, calls):
    # 同一组只做一次派发前复核。每个数据库查询仍在自己的读快照内核验授权，
    # 完成时各自实时复核，不能等整组返回才发现撤权。
    await agent.checkpoint()
    await agent.hooks.verify_access()
    if len(calls) == 1:
        return [await _invoke(agent, calls[0])]
    tasks = [asyncio.create_task(_invoke(agent, call)) for call in calls]
    try:
        return await asyncio.gather(*tasks)
    except BaseException:
        # gather 不会因某个工具撤权或失败而自动取消其余任务。
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        raise


async def _execute_group(agent: "Agent", calls, batch):
    started = []
    completed = 0
    try:
        for call in calls:
            await agent.checkpoint()
            name = call.function.name if call.function.name in agent.names else None
            started.append(name)
            agent.tool_count += 1
            agent.emit("tool_execution_start", tool=name)
        results = await _fetch(agent, calls)
        for call, result in zip(calls, results, strict=True):
            await agent.checkpoint()
            if len(calls) > 1:
                # 较早完成的结果可能等过慢查询，展示前再次复核。
                await agent.hooks.verify_access()
                await agent.checkpoint()
            try:
                if isinstance(result, ToolError):
                    raise result
                if isinstance(result, PreparedRead):
                    result = result.finish()
                if result.retain_batch:
                    agent.protected_batches.add(id(batch))
                status = "done"
            except ToolError as exc:
                result = ToolResult(f"工具调用失败，{exc}", {})
                status = "error"
            if call.function.name in agent.names:
                await agent.hooks.run_post_tool(call, result, status)
            tool_msg = result.as_message(call.id)
            sources = result.details.get("sources") if isinstance(result.details, dict) else None
            email_ids = sorted({s.email_id for s in sources.values() if hasattr(s, "email_id")}) if isinstance(sources, dict) else []
            agent.turn_items.append({
                "payload": tool_msg,
                "role": "tool",
                "tool_call_id": call.id,
                "tool_name": call.function.name if call.function.name in agent.names else None,
                "source_email_ids": email_ids,
                "is_cleared": False,
                "msg_index": len(agent.messages),
            })
            agent.messages.append(tool_msg)
            agent.seq_by_index.append(None)
            agent.emit("tool_execution_end", tool=started[completed], status=status)
            completed += 1
    finally:
        for name in started[completed:]:
            agent.emit("tool_execution_end", tool=name, status="error")


async def run_loop(agent: "Agent") -> Answer:
    try:
        return await _run(agent)
    except BudgetExceeded as exc:
        return Answer(f"{exc}，请缩小范围后重试。", agent.turn, agent.tool_count, "limit")


async def _run(agent: "Agent") -> Answer:
    skipped = 0
    truncated = False
    draft = None
    revision_accept = None
    for turn in range(1, MAX_TURNS + 1):
        await agent.checkpoint()
        closing = draft is not None or truncated or turn == MAX_TURNS or agent.tool_count >= MAX_TOOLS
        tools = None if closing else agent.tools
        if draft is not None:
            closing_note = revision_note
        elif closing:
            # 只用最后一轮回答，保留原有系统指令；不把未执行的调用伪装为已成功。
            message = (f"本轮仅收尾。已执行 {agent.tool_count} 次工具，另有 {skipped} 次申请未执行。"
                       "停止搜索和工具调用，直接回答用户最初的问题。严格保留用户的筛选条件与排除条件。"
                       "候选列表不能当作已确认结果，不要照抄候选或补齐编号。只列有明确证据支持的结果，"
                       "资料不足时承认无法核实。说明未完成范围，禁止宣称查全。")
            # 最后一次明确结束工具阶段。fit_context 仍以真实问题确定最新批次。
            if truncated:
                message += "上一轮模型输出被截断，该轮不完整的工具指令均未执行。"
            closing_note = {"role": "user", "content": "【程序收尾提醒】" + message +
                            "保留系统要求的原信标记，不要输出调用格式、内部 ref 或工具名，只输出最终答案。"}
        reserve = message_bytes(closing_note) if closing else 0
        cleared_now: dict[int, dict] = {}
        previous_messages = agent.messages
        agent.messages = fit_context(
            agent.messages, tools, protected=agent.protected_batches,
            reserve=reserve, clear=draft is None,
            token_count=agent.last_prompt_tokens,
            sticky_indices=agent.sticky_cleared_indices,
            cleared_out=cleared_now,
        )
        if cleared_now:
            agent.sticky_cleared_indices.update(cleared_now)
            item_by_idx = {item["msg_index"]: item for item in agent.turn_items if "msg_index" in item}
            for idx, replacement in cleared_now.items():
                call_id = replacement.get("tool_call_id")
                if call_id:
                    agent.cleared_tool_ids.add(call_id)
                if idx < len(agent.seq_by_index) and agent.seq_by_index[idx] is not None:
                    agent.cleared_seqs.add(agent.seq_by_index[idx])
                if idx in item_by_idx:
                    # 仅标记逻辑清理位，保留数据库里的原始 tool 返回以便历史回溯与来源图标渲染。
                    item_by_idx[idx]["is_cleared"] = True
        if agent.messages is not previous_messages and len(agent.messages) != len(previous_messages):
            # 兜底硬裁剪改变了消息长度，清空索引对齐以避免错误擦除新消息。
            agent.seq_by_index = [None] * len(agent.messages)
            agent.sticky_cleared_indices.clear()
            for item in agent.turn_items:
                item.pop("msg_index", None)
        if closing:
            agent.messages.append(closing_note)
            agent.seq_by_index.append(None)
        agent.turn = turn
        agent.emit("turn_start", status="revision" if draft is not None else None)
        requested = ()
        usage = None
        try:
            await agent.checkpoint()
            # 收尾先检查完整文本，避免供应商把工具协议当作普通文字推到网页。
            options = {"on_delta": agent.on_delta} if agent.on_delta and not closing else {}
            try:
                completion = await agent.model.chat(agent.messages, tools=tools,
                                                    max_tokens=OUTPUT_TOKENS, **options)
            except ModelError as exc:
                if draft is not None:
                    await agent.hooks.verify_access()
                    agent.turn_items.append({
                        "payload": {"role": "assistant", "content": draft},
                        "role": "assistant",
                        "tool_call_id": None,
                        "tool_name": None,
                        "source_email_ids": [],
                        "is_cleared": False,
                    })
                    return Answer(draft, turn, agent.tool_count, "done")
                if exc.code != "truncated" or closing or not agent.tool_count:
                    raise
                # 只使用已完整返回的工具结果，不解析截断的调用，不重发原请求。
                await agent.hooks.verify_access()
                truncated = True
                continue
            usage = read_usage(getattr(completion, "usage", None))
            if usage is not None:
                agent.last_prompt_tokens = usage.input
            await agent.checkpoint()
            await agent.hooks.verify_access()
            reply = completion.choices[0].message
            calls = reply.tool_calls or []
            if draft is not None:
                candidate = (reply.content or "").strip()
                if (not calls and candidate
                        and (revision_accept is None or revision_accept(draft, candidate))):
                    draft = candidate
                agent.turn_items.append({
                    "payload": {"role": "assistant", "content": draft},
                    "role": "assistant",
                    "tool_call_id": None,
                    "tool_name": None,
                    "source_email_ids": [],
                    "is_cleared": False,
                })
                agent.emit("message_update")
                return Answer(draft, turn, agent.tool_count, "done")
            requested = tuple(c.function.name if c.function.name in agent.names else "未注册工具" for c in calls)
            if not calls:
                text = (reply.content or "").strip()
                if not text:
                    raise ModelError("invalid_response")
                if closing and ("DSML" in text and "invoke" in text or "<tool_call>" in text):
                    raise BudgetExceeded("收尾未生成有效回答")
                if closing and agent.on_delta:
                    await agent.on_delta(text)
                if turn < MAX_TURNS:
                    decision = await agent.hooks.run_stop(text, stop_hook_active=False)
                    if decision.action == "block" and decision.reason:
                        revision_note = {"role": "user", "content": decision.reason}
                        previous = {"role": "assistant", "content": text}
                        # 修正不裁剪证据、不执行工具，只占剩下的一个主模型轮次。
                        if context.request_size([*agent.messages, previous, revision_note], None) <= context.INPUT_BYTES:
                            draft = text
                            revision_accept = decision.accept
                            agent.messages.append(previous)
                            agent.seq_by_index.append(None)
                            continue
                agent.turn_items.append({
                    "payload": {"role": "assistant", "content": text},
                    "role": "assistant",
                    "tool_call_id": None,
                    "tool_name": None,
                    "source_email_ids": [],
                    "is_cleared": False,
                })
                agent.emit("message_update")
                return Answer(text, turn, agent.tool_count, "done")

            if closing:
                raise BudgetExceeded("收尾时模型仍请求工具")
            # 对外保留完整申请记录。只把能执行的前缀和对应结果放入下一轮上下文。
            allowed = MAX_TOOLS - agent.tool_count
            skipped = max(0, len(calls) - allowed)
            calls = calls[:allowed]
            batch = reply.model_dump(include={"role", "content", "tool_calls"}, exclude_none=True)
            batch["tool_calls"] = batch["tool_calls"][:allowed]
            agent.turn_items.append({
                "payload": batch,
                "role": "assistant",
                "tool_call_id": None,
                "tool_name": None,
                "source_email_ids": [],
                "is_cleared": False,
                "msg_index": len(agent.messages),
            })
            agent.messages.append(batch)
            agent.seq_by_index.append(None)
            for group in _groups(agent, calls):
                await _execute_group(agent, group, batch)
        finally:
            agent.emit("turn_end", usage=usage, requested=requested)
    raise RuntimeError("模型请求次数上限必须大于零")
