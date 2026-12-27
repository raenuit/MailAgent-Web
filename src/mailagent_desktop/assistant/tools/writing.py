"""仅由本轮用户选择的目标授权。模型只负责主题和正文，不选择账户或地址。"""
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import select

from mailagent_desktop.adapters.base import AuthorizationRejected, MailboxChanged, ProviderUnavailable
from mailagent_desktop.agent.tools import ToolError, function_spec
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.drafts import (
    DraftConflict, DraftContent, DraftProtectionError, create_draft, get_draft, update_draft,
)
from mailagent_desktop.emails.models import EmailDraft
from mailagent_desktop.emails.reply import prepare_reply
from mailagent_desktop.emails.repository import source_rows
from mailagent_desktop.emails.sync import SyncConflict
from mailagent_desktop.storage.secrets import CredentialError
from . import MailSource


class WritingError(Exception):
    """终止本轮写作，不向模型回传数据库或凭证异常。"""


class WritingRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)
    mode: Literal["new", "reply", "edit"]
    request_id: UUID
    editor_preview: bool = False
    prior_requests: list[Annotated[str, Field(min_length=1, max_length=4000)]] = Field(
        default_factory=list, max_length=4)
    account_id: int | None = Field(default=None, gt=0, lt=2**63)
    original_email_id: int | None = Field(default=None, gt=0, lt=2**63)
    draft_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    expected_version: int | None = Field(default=None, ge=1, lt=2**63)

    @model_validator(mode="after")
    def target(self):
        if ((self.mode == "reply") != (self.original_email_id is not None)
                or (self.mode == "edit") != (self.draft_id is not None)
                or (self.mode == "edit") != (self.expected_version is not None)):
            raise ValueError("写作目标不明确")
        return self


class ReadDraft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class SaveDraft(ReadDraft):
    version: int = Field(ge=0, lt=2**63, description="read_draft 返回的版本，新稿为 0")
    subject: str = Field(max_length=998, pattern=r"^[^\r\n\x00]*$")
    body: str = Field(min_length=1)


SPECS = [
    function_spec("read_draft", "读取用户选定的当前稿或新稿模板、版本和原信引用。无参数。", ReadDraft),
    function_spec("save_draft", "只保存本地完整草稿，不发送。先读稿，下一轮再提交主题、纯文本正文及版本。", SaveDraft),
]


class WritingSession:
    def __init__(self, sessions, scope, request: WritingRequest):
        self.sessions, self.scope, self.request = sessions, scope, request
        self.owner = request.account_id
        self.original = request.original_email_id
        self.binding = None
        self.source = None
        self.saved = None
        self.proposal = None
        self.read_turn = None
        self.mail_turn = None
        self.content = DraftContent()

    async def prepare(self, *, pin=True, expected_source: MailSource | None = None):
        async with self.sessions() as db:
            await self.scope.verify(db)
            if self.request.draft_id:
                row = await db.get(EmailDraft, self.request.draft_id)
                if (not row or row.version != self.request.expected_version
                        or (row.is_reply and not row.original_email_id)
                        or (self.owner is not None and row.email_account_id != self.owner)):
                    raise WritingError("草稿或账户已变化，请重新选择草稿。")
                self.owner, self.original = row.email_account_id, row.original_email_id
                self.binding = row.binding_version
            if self.original:
                mail = (await source_rows(db, [self.original])).get(self.original)
                if not mail or (self.owner is not None and mail.email_account_id != self.owner):
                    raise WritingError("原信已失效或账户不匹配。")
                self.owner = mail.email_account_id
                self.source = MailSource(self.owner, mail.id, mail.uid_validity, mail.ref)
            if self.owner is not None:
                if self.owner not in self.scope.account_ids:
                    raise PermissionError
                account = await db.get(EmailAccount, self.owner)
                if not account or account.status != "active":
                    raise WritingError("发件账户不可用。")
                if self.binding is not None and self.binding != account.binding_version:
                    raise WritingError("账户已重新绑定，请先复核草稿。")
                self.binding = account.binding_version
            if expected_source and (self.source != expected_source or self.source.ref != expected_source.ref):
                raise WritingError("原信身份已变化，请重新选择。")
            if self.scope.pinned and (not self.source or self.scope.pinned != self.source.ref):
                raise WritingError("选中的原信与写作目标不一致。")
            if self.source:
                ref = self.scope.register(self.source, visible=False)
                if pin:
                    self.scope.pinned = ref

    async def verify(self, db):
        # 在实际写事务中复核，防止模型生成期间授权、绑定或原信发生变化。
        await self.scope.verify(db)
        if self.owner is not None:
            account = await db.get(EmailAccount, self.owner)
            if not account or account.status != "active" or account.binding_version != self.binding:
                raise WritingError("账户绑定已变化，请重新选择。")
        if self.source:
            row = (await source_rows(db, [self.original])).get(self.original)
            if not row or (row.email_account_id, row.uid_validity, row.ref) != (
                    self.owner, self.source.uid_validity, self.source.ref):
                raise WritingError("原信身份已变化，请重新选择。")

    async def read(self, turn):
        async with self.sessions() as db:
            await self.verify(db)
            if self.request.mode == "reply" and await db.scalar(select(EmailDraft.id).where(
                    EmailDraft.original_email_id == self.original)):
                raise WritingError("这封原信已有回复草稿，请打开已有稿后再修改。")
        if self.request.draft_id:
            draft = await get_draft(self.sessions, self.request.draft_id)
            if (not draft or draft.version != self.request.expected_version
                    or draft.original_email_id != self.original or draft.email_account_id != self.owner):
                raise WritingError("草稿已变化，请重新打开。")
            self.content = draft.content
        elif self.original:
            target = await prepare_reply(self.sessions, email_id=self.original, account_id=self.owner)
            self.content = DraftContent(to_addresses=(target.recipient,) if target.recipient else ())
        self.read_turn = turn
        return self.scope.result(dict(version=self.request.expected_version or 0,
                                      prior_requests=self.request.prior_requests,
                                      subject=self.content.subject, body=self.content.body,
                                      original_ref=self.source.ref if self.source else None))

    async def save(self, args, turn):
        if self.read_turn is None or self.read_turn >= turn:
            raise ToolError("先取得 read_draft 的结果，下一轮再保存")
        if self.source and (self.source.ref not in self.scope.read or self.mail_turn is None
                            or self.mail_turn >= turn):
            raise ToolError("请先读取选定原信的有效正文，再保存回复")
        return await self.persist(args)

    async def persist(self, args: SaveDraft):
        """共享本机保存逻辑。已有稿只能基于本次读取的内容更新。"""
        if self.read_turn is None or args.version != (self.request.expected_version or 0) or not args.body.strip():
            raise ToolError("版本不符或正文为空")
        if self.request.editor_preview:
            # 编辑器可能还留有未提交的手改。只在正常完成时把完整建议交给它。
            async with self.sessions() as db:
                await self.verify(db)
            self.proposal = args
            return self.scope.result(dict(prepared=True, saved=False, sent=False))
        content = self.content.model_copy(update={"subject": args.subject, "body": args.body})
        if self.request.draft_id:
            self.saved = await update_draft(self.sessions, self.request.draft_id, content,
                                            expected_version=args.version, guard=self.verify, ai_edit=True)
        else:
            saved = await create_draft(self.sessions, content, account_id=self.owner,
                                       original_email_id=self.original, request_id=self.request.request_id,
                                       guard=self.verify, ai_initial=True)
            if saved.content != content or saved.version != 1:
                raise WritingError("已有其他版本，未覆盖，请打开草稿核对。")
            self.saved = saved
        return self.scope.result(dict(saved=True, version=self.saved.version, sent=False))

    async def execute(self, name, arguments, turn):
        if self.saved or self.proposal:
            raise ToolError("本轮已处理草稿，请勿重复调用")
        try:
            if name == "read_draft":
                ReadDraft.model_validate_json(arguments)
                return await self.read(turn)
            return await self.save(SaveDraft.model_validate_json(arguments), turn)
        except ValidationError:
            raise ToolError("草稿参数无效，不能指定地址、账户或内部 ID") from None
        except (DraftConflict, DraftProtectionError) as exc:
            raise WritingError(str(exc)) from None
        except (SyncConflict, AuthorizationRejected, MailboxChanged, ProviderUnavailable, CredentialError):
            raise WritingError("回复地址补查失败，请检查账户和原信后重试。") from None
