"""与具体业务无关的轻量 Agent 生命周期 Hook 协议。

将“可拦截/可返修的门禁”与 events.py 中的“只读进度通知”分离：
- pre_tool：工具执行前拦截，返回 deny(reason) 时以 ToolError 形式反馈给模型
- post_tool：工具执行并完成权限复核后运行（适合登记活动、状态记录等）
- stop：模型准备交卷时核验，返回 block(reason, accept=...) 时触发有限次返修
- check_access：高危节点硬复核，抛异常直接终止本次运行
"""
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
import inspect
from typing import Literal

from openai.types.chat import ChatCompletionMessageToolCall

from .tools import ToolResult

Matcher = str | tuple[str, ...] | frozenset[str]
RevisionAccept = Callable[[str, str], bool]
ToolStatus = Literal["done", "error"]


@dataclass(frozen=True)
class HookDecision:
    """统一的 Hook 判定结果。"""
    action: Literal["allow", "deny", "block"] = "allow"
    reason: str | None = None
    accept: RevisionAccept | None = None


ALLOW = HookDecision()


def deny(reason: str) -> HookDecision:
    """拦截当前工具调用，并把带替代方案的原因交回模型。"""
    return HookDecision(action="deny", reason=reason)


def block(reason: str, *, accept: RevisionAccept | None = None) -> HookDecision:
    """阻断本轮结束，把需修正的原因反馈给模型；可选提供返修采纳条件。"""
    return HookDecision(action="block", reason=reason, accept=accept)


def _matches(matcher: Matcher, tool_name: str | None) -> bool:
    if matcher == "*":
        return True
    if tool_name is None:
        return False
    if isinstance(matcher, str):
        return matcher == tool_name
    return tool_name in matcher


PreToolHandler = Callable[[ChatCompletionMessageToolCall], HookDecision | None | Awaitable[HookDecision | None]]
PostToolHandler = Callable[[ChatCompletionMessageToolCall, ToolResult, ToolStatus], None | Awaitable[None]]
StopHandler = Callable[[str, bool], HookDecision | None | Awaitable[HookDecision | None]]
AccessCheck = Callable[[], Awaitable[None]]


@dataclass(frozen=True)
class PreToolHook:
    name: str
    handler: PreToolHandler
    matcher: Matcher = "*"


@dataclass(frozen=True)
class PostToolHook:
    name: str
    handler: PostToolHandler
    matcher: Matcher = "*"


@dataclass(frozen=True)
class StopHook:
    name: str
    handler: StopHandler


async def _maybe_await(value):
    if inspect.isawaitable(value):
        return await value
    return value


class HookRegistry:
    """集中管理一次 Agent 运行的生命周期门禁。"""

    def __init__(
        self,
        *,
        pre_tool: tuple[PreToolHook, ...] | list[PreToolHook] = (),
        post_tool: tuple[PostToolHook, ...] | list[PostToolHook] = (),
        stop: tuple[StopHook, ...] | list[StopHook] = (),
        check_access: AccessCheck | None = None,
    ):
        self.pre_tool = tuple(pre_tool)
        self.post_tool = tuple(post_tool)
        self.stop = tuple(stop)
        self.check_access = check_access

    async def verify_access(self) -> None:
        if self.check_access is not None:
            await self.check_access()

    async def run_pre_tool(self, call: ChatCompletionMessageToolCall) -> HookDecision:
        name = call.function.name
        for hook in self.pre_tool:
            if not _matches(hook.matcher, name):
                continue
            decision = await _maybe_await(hook.handler(call))
            if decision is not None and decision.action == "deny":
                return decision
        return ALLOW

    async def run_post_tool(
        self,
        call: ChatCompletionMessageToolCall,
        result: ToolResult,
        status: ToolStatus,
    ) -> None:
        name = call.function.name
        for hook in self.post_tool:
            if not _matches(hook.matcher, name):
                continue
            await _maybe_await(hook.handler(call, result, status))

    async def run_stop(self, text: str, *, stop_hook_active: bool = False) -> HookDecision:
        for hook in self.stop:
            decision = await _maybe_await(hook.handler(text, stop_hook_active))
            if decision is not None and decision.action == "block":
                return decision
        return ALLOW
