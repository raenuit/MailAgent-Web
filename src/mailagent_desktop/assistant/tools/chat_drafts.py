"""统一聊天的一次请求内，按授权邮箱、原信或草稿引用定位本机草稿。"""
import hashlib
import json
import secrets
from uuid import UUID, uuid5

from pydantic import Field, ValidationError, model_validator
from sqlalchemy import select

from mailagent_desktop.adapters.base import AuthorizationRejected, MailboxChanged, ProviderUnavailable
from mailagent_desktop.agent.tools import ToolError, function_spec
from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.emails.drafts import DraftConflict, DraftProtectionError
from mailagent_desktop.emails.models import EmailDraft
from mailagent_desktop.emails.sync import SyncConflict
from mailagent_desktop.storage.secrets import CredentialError
from .writing import ReadDraft, SaveDraft, WritingError, WritingRequest, WritingSession


class DraftTarget(ReadDraft):
    original_ref: str | None = Field(None, pattern=r"^M[a-f0-9]{16}$")
    draft_ref: str | None = Field(None, pattern=r"^D[a-f0-9]{16}$")
    account_ref: str | None = Field(None, pattern=r"^A[a-f0-9]{16}$")

    @model_validator(mode="after")
    def unique_target(self):
        if sum(bool(ref) for ref in (self.original_ref, self.draft_ref, self.account_ref)) > 1:
            raise ValueError("一次只指定一个目标")
        return self


class ChatSaveDraft(DraftTarget, SaveDraft):
    pass


SPECS = [
    function_spec("read_draft", "用 draft_ref 读现稿，或用 original_ref 读回复草稿或模板。"
                  "新信可用 account_ref 读空模板，单邮箱可省略。", DraftTarget),
    function_spec("save_draft", "只保存本机草稿，不发送。新建用 version=0，回复指定 original_ref，"
                  "新信多邮箱时指定 account_ref。改稿先 read_draft，沿用版本和 draft_ref 或 original_ref。"
                  "提交完整主题和正文。", ChatSaveDraft),
]


class ChatDrafts:
    def __init__(self, sessions, scope, request_id: UUID, *, ref_key: str | None = None):
        self.sessions, self.scope, self.request_id = sessions, scope, request_id
        self._ref_key = ref_key
        self._accounts = {}
        self._bindings = {}
        self._drafts: dict[str, str] = {}
        self._reads: dict[str, WritingSession] = {}

    async def prepare(self) -> str:
        """每次聊天开始时生成一次，返回供系统提示词使用的授权邮箱清单。"""
        async with self.sessions() as db:
            await self.scope.verify(db)
            accounts = (await db.scalars(select(EmailAccount).where(
                EmailAccount.id.in_(self.scope.account_ids), EmailAccount.status == "active"
            ).order_by(EmailAccount.id))).all()
        if self._accounts:
            raise RuntimeError("请为新请求创建独立的草稿工具")
        choices = []
        for account in accounts:
            ref = "A" + secrets.token_hex(8)
            self._accounts[ref] = account.id
            self._bindings[account.id] = account.binding_version
            choices.append(dict(email=account.email, account_ref=ref))
        if len(choices) == 1:
            return "复杂写作可按需加载 email-writing。当前只有一个可用邮箱，新信省略 account_ref。"
        return ("复杂写作可按需加载 email-writing。简单改稿可直接读写草稿。"
                "新信只有一个可用邮箱时可省略 account_ref，多个时按用户指定选择，不明确先询问。"
                "本轮可用邮箱清单 " + json.dumps(choices, ensure_ascii=False))

    def _account(self, ref):
        if ref is None and len(self._accounts) == 1:
            return next(iter(self._accounts.values()))
        if ref not in self._accounts:
            raise ToolError("请指定清单中的有效 account_ref")
        return self._accounts[ref]

    def _reference(self, draft_id):
        for ref, registered in self._drafts.items():
            if registered == draft_id:
                return ref
        if self._ref_key:
            ref = "D" + hashlib.sha256(f"{self._ref_key}:{draft_id}".encode("utf-8")).hexdigest()[:16]
        else:
            ref = "D" + secrets.token_hex(8)
        self._drafts[ref] = draft_id
        return ref

    async def register_conversation_drafts(self, conversation_id: str) -> dict[tuple[int, int], str | None]:
        """在多轮会话中恢复仍有效的历史草稿引用，确保跨轮 draft_ref 一致且撤权立即失效。"""
        from ..models import ChatTurn, ChatTurnDraft
        async with self.sessions() as db:
            await self.scope.verify(db)
            links = (await db.execute(
                select(ChatTurnDraft.turn_id, ChatTurnDraft.ordinal, ChatTurnDraft.draft_id)
                .join(ChatTurn, ChatTurn.id == ChatTurnDraft.turn_id)
                .where(ChatTurn.conversation_id == conversation_id)
                .order_by(ChatTurnDraft.turn_id, ChatTurnDraft.ordinal)
            )).all()
            if not links:
                return {}
            rows = await db.scalars(select(EmailDraft).where(
                EmailDraft.id.in_({d for _, _, d in links}),
                EmailDraft.email_account_id.in_(self._bindings),
            ))
            valid = {row.id for row in rows if row.binding_version == self._bindings[row.email_account_id]}
        return {(tid, ordinal): (self._reference(did) if did in valid else None) for tid, ordinal, did in links}

    async def register_draft(self, draft_id: str) -> str:
        """仅由应用为会话中的已有草稿卡片签发引用。"""
        async with self.sessions() as db:
            await self.scope.verify(db)
            row = await db.get(EmailDraft, draft_id)
            self._check_row(row)
        return self._reference(draft_id)

    async def card_refs(self, links):
        """仅登记可见且仍在授权范围内的卡片。保留失效位置，不顺移序号。"""
        if not links:
            return {}
        async with self.sessions() as db:
            await self.scope.verify(db)
            rows = await db.scalars(select(EmailDraft).where(
                EmailDraft.id.in_([key for _, key in links]),
                EmailDraft.email_account_id.in_(self._bindings)))
            valid = {row.id for row in rows if row.binding_version == self._bindings[row.email_account_id]}
        return {n: self._reference(key) if key in valid else None for n, key in links}

    def _check_row(self, row):
        if (not row or row.email_account_id not in self._bindings
                or row.binding_version != self._bindings[row.email_account_id]):
            raise ToolError("草稿不可用或邮箱绑定已变更")

    async def _open(self, args, turn):
        source = None
        row = None
        async with self.sessions() as db:
            await self.scope.verify(db)
            if args.draft_ref:
                draft_id = self._drafts.get(args.draft_ref)
                if not draft_id:
                    raise ToolError("请使用本轮有效的 draft_ref")
                row = await db.get(EmailDraft, draft_id)
                self._check_row(row)
                owner = row.email_account_id
            elif args.original_ref:
                source = self.scope.sources.get(args.original_ref)
                if not source:
                    raise ToolError("请使用本轮有效的 original_ref")
                owner = source.account_id
                row = await db.scalar(select(EmailDraft).where(
                    EmailDraft.original_email_id == source.email_id))
                if row:
                    self._check_row(row)
            else:
                owner = self._account(args.account_ref)

        if owner not in self._bindings:
            raise ToolError("邮箱不可用")
        if row:
            target = dict(mode="edit", draft_id=row.id, expected_version=row.version)
        elif source:
            target = dict(mode="reply", original_email_id=source.email_id)
        else:
            target = dict(mode="new")
        # 同一请求的多封回复分别去重。独立新信按完整内容区分，重试相同新信只创建一次。
        key = args.original_ref or args.draft_ref or "new"
        if not row and not source and isinstance(args, ChatSaveDraft):
            key = json.dumps([args.subject, args.body])
        request = WritingRequest(**target, account_id=owner, request_id=uuid5(
            self.request_id, f"{owner}:{key}"))
        writer = WritingSession(self.sessions, self.scope, request)
        await writer.prepare(pin=False, expected_source=source)
        if writer.binding != self._bindings[owner]:
            raise ToolError("邮箱或原信已变化，请重新选择")
        await writer.read(turn)
        return writer

    async def _read(self, args, turn):
        writer = await self._open(args, turn)
        draft_ref = None
        if writer.request.draft_id:
            draft_ref = self._reference(writer.request.draft_id)
            self._reads[draft_ref] = writer
            if writer.source:
                self._reads[writer.source.ref] = writer
        return self.scope.result(dict(draft_ref=draft_ref,
                                      original_ref=writer.source.ref if writer.source else None,
                                      version=writer.request.expected_version or 0,
                                      subject=writer.content.subject, body=writer.content.body))

    async def _save(self, args, turn):
        if not args.body.strip():
            raise ToolError("正文不能为空")
        if args.version or args.draft_ref:
            writer = self._reads.get(args.draft_ref or args.original_ref)
            if not writer or writer.saved:
                raise ToolError("请先用 read_draft 读取当前草稿和版本")
        else:
            writer = await self._open(args, turn)
            if writer.request.draft_id:
                raise ToolError("已有回复草稿，请先 read_draft 再修改")
        await writer.persist(args)
        saved = writer.saved
        return self.scope.result(dict(saved=True, sent=False, version=saved.version,
                                      draft_ref=self._reference(saved.id),
                                      original_ref=writer.source.ref if writer.source else None),
                                 draft_id=saved.id, version=saved.version)

    async def execute(self, name, arguments, turn):
        try:
            if name == "read_draft":
                return await self._read(DraftTarget.model_validate_json(arguments), turn)
            if name == "save_draft":
                return await self._save(ChatSaveDraft.model_validate_json(arguments), turn)
            raise ToolError("未知草稿工具")
        except ValidationError:
            raise ToolError("请检查引用、版本、主题和正文，不可指定地址或内部 ID") from None
        except (WritingError, DraftConflict, DraftProtectionError) as exc:
            raise ToolError(str(exc)) from None
        except (SyncConflict, AuthorizationRejected, MailboxChanged, ProviderUnavailable, CredentialError):
            raise ToolError("回复地址补查失败，请检查账户和原信后重试。") from None
