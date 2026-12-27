from datetime import datetime
import json
import secrets

from sqlalchemy import CheckConstraint, ForeignKey, Index, Text, TypeDecorator, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from mailagent_desktop.email_accounts.models import EmailAccount
from mailagent_desktop.storage.database import Base, UTCText, utc_now


class Recipients(TypeDecorator[list[str]]):
    impl = Text
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError("收件人必须是字符串数组")
        return json.dumps(value, ensure_ascii=False)

    def process_result_value(self, value, dialect):
        return json.loads(value)


class Mailbox:
    email_account_id: Mapped[int] = mapped_column(ForeignKey(EmailAccount.id, ondelete="CASCADE"))
    folder: Mapped[str] = mapped_column(Text, server_default="INBOX")
    uid_validity: Mapped[int]


VALID_VERSION = "typeof(uid_validity) = 'integer' AND uid_validity BETWEEN 1 AND 4294967295"


class EmailSyncState(Mailbox, Base):
    __tablename__ = "email_sync_states"
    __table_args__ = (
        UniqueConstraint("email_account_id", "folder", name="uq_sync_account_folder"),
        CheckConstraint(VALID_VERSION, name="ck_sync_version"),
        CheckConstraint("typeof(last_uid) = 'integer' AND last_uid BETWEEN 0 AND 4294967295",
                        name="ck_sync_last"),
        CheckConstraint("oldest_uid IS NULL OR (typeof(oldest_uid) = 'integer' "
                        "AND oldest_uid BETWEEN 1 AND last_uid)", name="ck_sync_oldest"),
        CheckConstraint("(last_uid = 0) = (oldest_uid IS NULL)", name="ck_sync_empty"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    last_uid: Mapped[int] = mapped_column(server_default="0")
    oldest_uid: Mapped[int | None]
    initial_sync_completed: Mapped[bool] = mapped_column(server_default="0")
    last_synced_at: Mapped[datetime] = mapped_column(UTCText)


class Email(Mailbox, Base):
    __tablename__ = "emails"
    __table_args__ = (
        UniqueConstraint("email_account_id", "folder", "uid_validity", "uid",
                         name="uq_emails_imap_key"),
        CheckConstraint(VALID_VERSION, name="ck_email_version"),
        CheckConstraint("typeof(uid) = 'integer' AND uid BETWEEN 1 AND 4294967295",
                        name="ck_email_uid"),
        CheckConstraint("json_valid(recipients) AND json_type(recipients) = 'array'",
                        name="ck_email_recipients"),
        CheckConstraint("body_error IN ('too_large', 'missing', 'parse_error')",
                        name="ck_email_body_error"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    ref: Mapped[str] = mapped_column(Text, default=lambda: "M" + secrets.token_hex(8), server_default="")
    uid: Mapped[int]
    message_id: Mapped[str | None] = mapped_column(Text)
    reply_from: Mapped[str | None] = mapped_column(Text)
    reply_to: Mapped[str | None] = mapped_column(Text)
    in_reply_to: Mapped[str | None] = mapped_column(Text)
    references_header: Mapped[str | None] = mapped_column(Text)
    reply_headers_checked: Mapped[bool] = mapped_column(server_default="0")
    subject: Mapped[str | None] = mapped_column(Text)
    sender: Mapped[str | None] = mapped_column(Text)
    recipients: Mapped[list[str]] = mapped_column(Recipients, server_default="[]")
    received_at: Mapped[datetime] = mapped_column(UTCText)
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)
    parts_checked: Mapped[int] = mapped_column(server_default="0")
    body_error: Mapped[str | None] = mapped_column(Text)


Index("ux_emails_ref", Email.ref, unique=True)
Index("ix_emails_inbox", Email.received_at.desc(), Email.id.desc())
Index("ix_emails_account_inbox", Email.email_account_id, Email.received_at.desc(), Email.id.desc())


class EmailBody(Base):
    __tablename__ = "email_bodies"
    email_id: Mapped[int] = mapped_column(ForeignKey(Email.id, ondelete="CASCADE"),
                                         primary_key=True, autoincrement=False)
    body_text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)


class Attachment(Base):
    __tablename__ = "email_attachments"
    __table_args__ = (
        UniqueConstraint("email_id", "part_id", name="uq_attachment_part"),
        CheckConstraint("size_bytes >= 0", name="ck_attachment_size"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    email_id: Mapped[int] = mapped_column(ForeignKey(Email.id, ondelete="CASCADE"))
    part_id: Mapped[str] = mapped_column(Text)
    filename: Mapped[str] = mapped_column(Text)
    content_type: Mapped[str] = mapped_column(Text)
    encoding: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int]
    downloaded_at: Mapped[datetime | None] = mapped_column(UTCText)
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)


class EmailDraft(Base):
    __tablename__ = "email_drafts"
    __table_args__ = (
        UniqueConstraint("original_email_id", name="uq_draft_original"),
        CheckConstraint("version >= 1", name="ck_draft_version"),
        CheckConstraint(
            "(email_account_id IS NULL AND binding_version IS NULL) OR "
            "(email_account_id IS NOT NULL AND binding_version IS NOT NULL AND binding_version >= 1)",
            name="ck_draft_binding"),
        CheckConstraint(
            "(is_reply = 0 AND original_email_id IS NULL) OR "
            "(is_reply = 1 AND email_account_id IS NOT NULL)", name="ck_draft_kind"),
        CheckConstraint("typeof(ciphertext) = 'blob' AND length(ciphertext) > 0",
                        name="ck_draft_ciphertext"),
    )

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    email_account_id: Mapped[int | None] = mapped_column(ForeignKey(EmailAccount.id, ondelete="CASCADE"))
    binding_version: Mapped[int | None]
    # 原信被删除后仍能区分失去原信的回复与独立新信。
    is_reply: Mapped[bool]
    original_email_id: Mapped[int | None] = mapped_column(ForeignKey(Email.id, ondelete="SET NULL"))
    ciphertext: Mapped[bytes] = mapped_column(deferred=True)
    undo_ciphertext: Mapped[bytes | None] = mapped_column(deferred=True)
    version: Mapped[int] = mapped_column(server_default="1")
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)


Index("ix_drafts_updated", EmailDraft.updated_at.desc(), EmailDraft.id.desc())
Index("ix_drafts_account", EmailDraft.email_account_id, EmailDraft.updated_at.desc(), EmailDraft.id.desc())


class DraftCreation(Base):
    """只记录首次创建请求。删除草稿后保留空关联，防止延迟重试重新建稿。"""
    __tablename__ = "draft_creations"

    request_id: Mapped[str] = mapped_column(Text, primary_key=True)
    draft_id: Mapped[str | None] = mapped_column(
        ForeignKey(EmailDraft.id, ondelete="SET NULL"), index=True)


class SendAttempt(Base):
    __tablename__ = "send_attempts"
    __table_args__ = (
        CheckConstraint("status IN ('sending','accepted','failed','unknown')", name="ck_send_status"),
        Index("ix_attempt_draft", "draft_id", "id"),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    draft_id: Mapped[str] = mapped_column(Text)
    draft_version: Mapped[int]
    account_id: Mapped[int] = mapped_column(ForeignKey(EmailAccount.id, ondelete="CASCADE"))
    binding_version: Mapped[int]
    idempotency_key: Mapped[str] = mapped_column(Text, unique=True)
    message_id: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(Text)
    error_message: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)
    finished_at: Mapped[datetime | None] = mapped_column(UTCText)
