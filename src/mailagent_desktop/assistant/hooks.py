"""MailAgent 聊天运行时的统一门禁清单（Hook Registry）。

所有跨工具/跨模式的生命周期门禁集中在这里装配，便于一眼看清：
- check_access：每个高危节点实时复核邮箱授权与模型配置版本
- pre_tool：工具调用前的模式拦截与技能白名单拦截（deny 后反馈给模型）
- post_tool：工具成功返回并复核权限后的活动登记、草稿状态登记与写作状态记录
- stop：模型准备结束回答时的确定性核验（当前收口引用核验）

注：依赖已解析 JSON 参数或数据库读快照的细粒度校验仍留在对应工具内部
（如 search_mail 续页校验、analyze_emails 参数与技能校验、history_index 同参去重、
writing / chat_drafts 的 read_draft 前置与乐观锁版本校验）。
"""
from collections.abc import Callable

from mailagent_desktop.agent.hooks import (
    ALLOW,
    HookDecision,
    HookRegistry,
    PostToolHook,
    PreToolHook,
    StopHook,
    ToolStatus,
    block,
    deny,
)
from mailagent_desktop.agent.tools import ToolError, ToolResult

from .citations import accept_revision as accept_citation_revision
from .citations import review as citation_review
from .tools import load_skill

_HISTORY_TOOLS = ("list_conversations", "search_history", "read_history")
_DRAFT_TOOLS = ("read_draft", "save_draft")
_MAIL_TOOLS = ("search_mail", "read_mail")
_SKILL_GATE_EXEMPT = frozenset({
    "calculate",
    *_HISTORY_TOOLS,
    "load_skill",
    "analyze_emails",  # analyze_emails 内部在 JSON 校验及调用轨迹记录后复核 check_tool
})


def _mode_guard(allowed: bool, reason: str):
    def check(_call) -> HookDecision:
        return ALLOW if allowed else deny(reason)
    return check


def build_mail_hooks(
    *,
    scope,
    skill_session: load_skill.SkillSession,
    run=None,
    writer=None,
    drafts=None,
    batch=None,
    follow=None,
    writing=None,
    conv_index=None,
    turn_provider: Callable[[], int] = lambda: 0,
) -> HookRegistry:
    """按本次问答模式装配全部 Hook，不改变既有业务行为。"""

    def skill_tool_gate(call) -> HookDecision:
        name = call.function.name
        if name in _SKILL_GATE_EXEMPT:
            return ALLOW
        if drafts and (name in _DRAFT_TOOLS or name in load_skill.BASE_MAIL_TOOLS):
            return ALLOW
        try:
            skill_session.check_tool(name)
        except ToolError as exc:
            return deny(str(exc))
        return ALLOW

    def record_skill_activity(_call, result: ToolResult, status: ToolStatus) -> None:
        if status == "done" and run and result.retain_batch and skill_session.active is not None:
            run.pending_activity = dict(kind="skill", name=skill_session.active.metadata.name)

    async def record_draft_saved(_call, result: ToolResult, status: ToolStatus) -> None:
        if status != "done" or not run:
            return
        if drafts and "draft_id" in result.details:
            await scope.check_access()
            run.record_draft(**result.details)
        elif writer and writer.saved:
            await scope.check_access()
            run.draft_saved = True
            run.drafts[1] = writer.saved.id
            run.emit("draft_saved", draft_id=writer.saved.id, version=writer.saved.version)

    def record_writer_mail_turn(_call, _result: ToolResult, status: ToolStatus) -> None:
        if status == "done" and writer:
            writer.mail_turn = turn_provider()

    def record_mail_activity(_call, result: ToolResult, status: ToolStatus) -> None:
        if status == "done" and run:
            run.pending_activity = result.details.get("activity")

    def citation_stop_hook(text: str, stop_hook_active: bool) -> HookDecision:
        if stop_hook_active:
            return ALLOW
        note = citation_review(text, scope)
        if not note:
            return ALLOW
        return block(note, accept=lambda old, new: accept_citation_revision(old, new, scope))

    pre_tool = [
        PreToolHook(
            name="calculate_mode_guard",
            matcher="calculate",
            handler=_mode_guard(not (writing or batch), "当前模式不支持计算工具"),
        ),
        PreToolHook(
            name="history_mode_guard",
            matcher=_HISTORY_TOOLS,
            handler=_mode_guard(bool(follow and not writing and conv_index), "当前模式无法查询历史会话"),
        ),
        PreToolHook(
            name="skill_tool_gate",
            matcher="*",
            handler=skill_tool_gate,
        ),
    ]

    post_tool = [
        PostToolHook(name="record_skill_activity", matcher="load_skill", handler=record_skill_activity),
        PostToolHook(name="record_draft_saved", matcher=_DRAFT_TOOLS, handler=record_draft_saved),
        PostToolHook(name="record_writer_mail_turn", matcher="read_mail", handler=record_writer_mail_turn),
        PostToolHook(name="record_mail_activity", matcher=_MAIL_TOOLS, handler=record_mail_activity),
    ]

    stop = () if batch else (StopHook(name="citation_review", handler=citation_stop_hook),)

    return HookRegistry(
        pre_tool=pre_tool,
        post_tool=post_tool,
        stop=stop,
        check_access=scope.check_access,
    )
