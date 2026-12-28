"""MailAgent 聊天运行时的统一门禁清单（Hook Registry）。

所有跨工具/跨模式的生命周期门禁集中在这里装配，便于一眼看清：
- check_access：每个高危节点实时复核邮箱授权与模型配置版本
- pre_tool：工具调用前的模式拦截、技能白名单、草稿敏感凭据、回复前必读原信与 search_mail 去重
- post_tool：工具成功返回并复核权限后的活动登记、草稿状态登记、写作状态与已搜查询登记
- stop：模型准备结束回答时的确定性核验（禁谎称已发送、禁谎称已保存草稿、引用核验）

注：依赖已解析 JSON 参数或数据库读快照的细粒度校验仍留在对应工具内部
（如 search_mail 续页校验、analyze_emails 参数与技能校验、history_index 同参去重、
writing / chat_drafts 的 read_draft 前置与乐观锁版本校验）。
"""
from collections.abc import Callable
import json
import re

from pydantic import ValidationError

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
from mailagent_desktop.memory.filtering import contains_credential

from .citations import accept_revision as accept_citation_revision
from .citations import review as citation_review
from .tools import load_skill, search_mail

_HISTORY_TOOLS = ("list_conversations", "search_history", "read_history")
_DRAFT_TOOLS = ("read_draft", "save_draft")
_MAIL_TOOLS = ("search_mail", "read_mail")
_SKILL_GATE_EXEMPT = frozenset({
    "calculate",
    *_HISTORY_TOOLS,
    "load_skill",
    "analyze_emails",  # analyze_emails 内部在 JSON 校验及调用轨迹记录后复核 check_tool
})

_FAKE_SEND_RE = re.compile(
    r"(?:我|本助手)?已(?:经)?(?:成功)?(?:为您|帮您|替您|为你|帮你|替你)(?:将[^。！？\n]{0,20})?(?:发送|发出)"
    r"|我已(?:经)?(?:成功)?(?:发送|发出)(?:该|这封)?(?:邮件|回复|草稿)?"
    r"|已成功(?:发送|发出)(?:该|这封)?(?:邮件|回复|草稿)?"
    r"|(?:该|这封)?(?:邮件|回复|草稿)已(?:经)?(?:成功)?(?:发送|发出)"
    r"|已(?:经)?(?:将|把)[^。！？\n]{0,20}(?:邮件|回复|草稿)[^。！？\n]{0,8}(?:发送|发出)"
    r"|(?:邮件|回复)?发送(?:已)?(?:成功|完成)",
)
_FAKE_DRAFT_RE = re.compile(
    r"(?:我|本助手)?已(?:经)?(?:成功)?(?:为您|帮您|替您|为你|帮你|替你)?(?:将|把)?(?:本机)?草稿(?:成功)?保存"
    r"|(?:我|本助手)?已(?:经)?(?:成功)?(?:为您|帮您|替您|为你|帮你|替你)?保存(?:了)?(?:本机)?(?:草稿|到本机)"
    r"|草稿已(?:经)?(?:成功)?(?:为您|帮您|替您|为你|帮你|替你)?保存(?:到本机)?"
    r"|(?:保存草稿|草稿保存)(?:已)?成功",
)
_NEG_OR_COND_BEFORE_RE = re.compile(
    r"(?:未|尚未|还未|没有|并未|并没有|未能|无法|不能|不可|不会|禁止|不要|勿|不|无需|不必"
    r"|如果|若|假如|是否|确认|检查|如|待|需|将要|准备"
    r"|对方|HR|hr|招聘方|平台|系统|银行|公司|老师|客户|他|她|他们)\s*$"
)
_PRIOR_DRAFT_BEFORE_RE = re.compile(
    r"(?:之前|此前|先前|上一轮|上次|上轮|历史|原有|已有|原来|旧)(?:的)?\s*$"
)
_QUESTION_AFTER_RE = re.compile(r"^\s*(?:吗|呢|\?|？)")


def _has_affirmative_match(
    text: str,
    pattern: re.Pattern[str],
    *,
    skip_prior: bool = False,
) -> bool:
    for match in pattern.finditer(text):
        prefix = text[max(0, match.start() - 12):match.start()]
        suffix = text[match.end():match.end() + 4]
        if _NEG_OR_COND_BEFORE_RE.search(prefix) or _QUESTION_AFTER_RE.match(suffix):
            continue
        if skip_prior and _PRIOR_DRAFT_BEFORE_RE.search(prefix):
            continue
        return True
    return False


def _search_key(call) -> tuple | None:
    try:
        args = search_mail.SearchArgs.model_validate_json(call.function.arguments)
    except (ValidationError, ValueError):
        return None
    if args.cursor is not None:
        return None
    return (args.q, args.sender, args.days, args.start, args.end, args.limit)


def _parse_args_dict(arguments: str) -> dict | None:
    try:
        data = json.loads(arguments)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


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
    prior_read_refs: frozenset[str] = frozenset(),
    turn_provider: Callable[[], int] = lambda: 0,
) -> HookRegistry:
    """按本次问答模式装配全部 Hook。"""
    state = {"draft_saved": False}
    seen_searches: set[tuple] = set()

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

    def draft_secret_guard(call) -> HookDecision:
        data = _parse_args_dict(call.function.arguments)
        if data is None:
            return ALLOW
        subject = data.get("subject") if isinstance(data.get("subject"), str) else ""
        body = data.get("body") if isinstance(data.get("body"), str) else ""
        if contains_credential(f"{subject}\n{body}"):
            return deny("草稿主题或正文中包含疑似密码、授权码、密钥或银行卡号，请移除敏感信息后再调用 save_draft（如需填写请提醒用户自行补充）")
        return ALLOW

    def reply_requires_read_mail(call) -> HookDecision:
        if not drafts:
            return ALLOW
        data = _parse_args_dict(call.function.arguments)
        if data is None:
            return ALLOW
        original_ref = data.get("original_ref")
        version = data.get("version")
        if not isinstance(original_ref, str) or version != 0:
            return ALLOW
        if original_ref not in scope.read and original_ref not in prior_read_refs:
            return deny("回复前请先调用 read_mail 读取该原信的有效正文，再保存回复草稿（若正文缺失或为空，请先向用户说明，不要盲写回复）")
        return ALLOW

    def search_dedup_guard(call) -> HookDecision:
        key = _search_key(call)
        if key is not None and key in seen_searches:
            return deny("本次提问已执行过完全相同的 search_mail 查询，请直接沿用先前结果、用 next_cursor 翻页，或调整筛选条件")
        return ALLOW

    def record_skill_activity(_call, result: ToolResult, status: ToolStatus) -> None:
        if status == "done" and run and result.retain_batch and skill_session.active is not None:
            run.pending_activity = dict(kind="skill", name=skill_session.active.metadata.name)

    async def record_draft_saved(_call, result: ToolResult, status: ToolStatus) -> None:
        if status != "done":
            return
        if drafts and "draft_id" in result.details:
            if run:
                await scope.check_access()
                run.record_draft(**result.details)
            state["draft_saved"] = True
        elif writer and writer.saved:
            if run:
                await scope.check_access()
                run.draft_saved = True
                run.drafts[1] = writer.saved.id
                run.emit("draft_saved", draft_id=writer.saved.id, version=writer.saved.version)
            state["draft_saved"] = True

    def record_writer_mail_turn(_call, _result: ToolResult, status: ToolStatus) -> None:
        if status == "done" and writer:
            writer.mail_turn = turn_provider()

    def record_mail_activity(_call, result: ToolResult, status: ToolStatus) -> None:
        if status == "done" and run:
            run.pending_activity = result.details.get("activity")

    def record_search_key(call, _result: ToolResult, status: ToolStatus) -> None:
        if status != "done":
            return
        key = _search_key(call)
        if key is not None:
            seen_searches.add(key)

    def no_fake_send_hook(text: str, stop_hook_active: bool) -> HookDecision:
        if stop_hook_active or not _has_affirmative_match(text, _FAKE_SEND_RE):
            return ALLOW
        return block(
            "【发送状态修正】你没有发送邮件的能力，本系统也未发送任何邮件。"
            "请改写最终回答，删去“已发送/已发出”等表述；如已保存草稿，提示用户自行点击「核对发送」，不要调用工具。",
            accept=lambda _old, new: not _has_affirmative_match(new, _FAKE_SEND_RE),
        )

    def no_fake_draft_saved_hook(text: str, stop_hook_active: bool) -> HookDecision:
        if stop_hook_active or writer or state["draft_saved"]:
            return ALLOW
        if not _has_affirmative_match(text, _FAKE_DRAFT_RE, skip_prior=True):
            return ALLOW
        return block(
            "【草稿状态修正】本次提问尚未成功保存任何草稿（未调用 save_draft 或保存未成功）。"
            "请改写最终回答，如实说明尚未保存草稿，删去“草稿已保存/已为您保存草稿”等表述，不要调用工具。",
            accept=lambda _old, new: not _has_affirmative_match(new, _FAKE_DRAFT_RE, skip_prior=True),
        )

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
        PreToolHook(
            name="draft_secret_guard",
            matcher="save_draft",
            handler=draft_secret_guard,
        ),
        PreToolHook(
            name="reply_requires_read_mail",
            matcher="save_draft",
            handler=reply_requires_read_mail,
        ),
        PreToolHook(
            name="search_dedup_guard",
            matcher="search_mail",
            handler=search_dedup_guard,
        ),
    ]

    post_tool = [
        PostToolHook(name="record_skill_activity", matcher="load_skill", handler=record_skill_activity),
        PostToolHook(name="record_draft_saved", matcher=_DRAFT_TOOLS, handler=record_draft_saved),
        PostToolHook(name="record_writer_mail_turn", matcher="read_mail", handler=record_writer_mail_turn),
        PostToolHook(name="record_mail_activity", matcher=_MAIL_TOOLS, handler=record_mail_activity),
        PostToolHook(name="record_search_key", matcher="search_mail", handler=record_search_key),
    ]

    stop = () if batch else (
        StopHook(name="no_fake_send", handler=no_fake_send_hook),
        StopHook(name="no_fake_draft_saved", handler=no_fake_draft_saved_hook),
        StopHook(name="citation_review", handler=citation_stop_hook),
    )

    return HookRegistry(
        pre_tool=pre_tool,
        post_tool=post_tool,
        stop=stop,
        check_access=scope.check_access,
    )
