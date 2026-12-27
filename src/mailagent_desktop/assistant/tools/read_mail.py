"""只读本轮检索得到的邮件，禁止传入本地 ID 或附件路径。"""
from pydantic import BaseModel, ConfigDict, Field

from mailagent_desktop.agent.tools import ToolError
from mailagent_desktop.emails.repository import get_email


class ReadArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    ref: str = Field(pattern=r"^M[0-9a-f]{16}$", description="本轮搜索或历史清单中的有效引用")


async def read_mail(db, scope, args: ReadArgs):
    source = scope.sources.get(args.ref)
    if not source or source.account_id not in scope.account_ids:
        raise ToolError("未知邮件引用，请先搜索")
    mail = await get_email(db, source.email_id, source=(source.account_id, source.uid_validity))
    if mail is None:
        raise ToolError("邮件引用已失效，请重新搜索")
    return lambda _budget: _finish(scope, source, mail, args.ref)


def _finish(scope, source, mail, ref):
    scope.register(source)
    body = mail.body_text or ""
    has_text = bool(body.strip())
    if has_text:
        scope.read.add(ref)
    return scope.result({
        **scope.citation_fields(ref), "ref": ref, "subject": (mail.subject or "")[:300],
        "body_status": "empty" if mail.body_status == "ready" and not has_text else mail.body_status,
        "body_error": mail.body_error, "body": body,
        "truncated": False, "attachment_count": mail.attachment_count,
    }, sources={ref: source}, activity={
        "kind": "read", "subject": (mail.subject or "（无主题）")[:300], "has_text": has_text,
    })
