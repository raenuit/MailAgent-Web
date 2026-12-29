"""MailAgent 聊天运行时的通用安全正则与参数解析辅助（供 MCP HookRegistry 复用）。"""
import json
import re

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


def _parse_args_dict(arguments: str) -> dict | None:
    try:
        data = json.loads(arguments)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None
