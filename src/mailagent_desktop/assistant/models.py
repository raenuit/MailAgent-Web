from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from mailagent_desktop.storage.database import Base, UTCText, utc_now


class ModelSettings(Base):
    __tablename__ = "model_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_model_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[str] = mapped_column(Text)
    base_url: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    key_ciphertext: Mapped[bytes] = mapped_column(deferred=True)


class AIGrant(Base):
    __tablename__ = "ai_grants"

    account_id: Mapped[int] = mapped_column(
        ForeignKey("email_accounts.id", ondelete="CASCADE"), primary_key=True,
    )
    settings_id: Mapped[int] = mapped_column(
        ForeignKey("model_settings.id", ondelete="CASCADE"),
    )


class ChatConversation(Base):
    __tablename__ = "chat_conversations"
    __table_args__ = (Index("ix_chat_recent", "updated_at", "id"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    confirmed_base_url: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)


class ChatConversationAccount(Base):
    __tablename__ = "chat_conversation_accounts"
    __table_args__ = (Index("ix_chat_by_account", "account_id", "conversation_id"),)

    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("email_accounts.id"), primary_key=True)


class ChatTurnDraft(Base):
    __tablename__ = "chat_turn_drafts"
    __table_args__ = (UniqueConstraint("turn_id", "ordinal", name="uq_draft_position"),)
    ordinal: Mapped[int]

    turn_id: Mapped[int] = mapped_column(ForeignKey("chat_turns.id", ondelete="CASCADE"), primary_key=True)
    draft_id: Mapped[str] = mapped_column(ForeignKey("email_drafts.id", ondelete="CASCADE"), primary_key=True, index=True)


class ChatTurn(Base):
    __tablename__ = "chat_turns"
    __table_args__ = (
        UniqueConstraint("conversation_id", "request_id", name="uq_chat_request"),
        Index("ix_chat_history", "conversation_id", "id"),
        Index("ix_dream_pending", "dreamed_at", "id"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("chat_conversations.id", ondelete="CASCADE"))
    request_id: Mapped[str] = mapped_column(Text)
    question: Mapped[str] = mapped_column(Text)
    answer: Mapped[str] = mapped_column(Text)
    dream_allowed: Mapped[bool | None]
    dreamed_at: Mapped[datetime | None] = mapped_column(UTCText)
    citation_offsets: Mapped[str | None] = mapped_column(Text)
    drafts: Mapped[list[ChatTurnDraft]] = relationship(
        order_by=ChatTurnDraft.ordinal, lazy="selectin", viewonly=True)
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)


class ChatTurnSource(Base):
    __tablename__ = "chat_turn_sources"
    __table_args__ = (
        CheckConstraint("ordinal >= 1", name="ck_chat_ordinal"),
        UniqueConstraint("turn_id", "email_id", name="uq_chat_source"),
    )

    turn_id: Mapped[int] = mapped_column(ForeignKey("chat_turns.id", ondelete="CASCADE"), primary_key=True)
    ordinal: Mapped[int] = mapped_column(primary_key=True)
    account_id: Mapped[int]
    # 邮件删除后仍保留原序号，不能级联删除、重排或重新分配给别的邮件。
    email_id: Mapped[int]
    uid_validity: Mapped[int]
    uid: Mapped[int]


class ChatContextState(Base):
    __tablename__ = "chat_context_state"
    __table_args__ = (
        CheckConstraint("generation >= 0", name="ck_context_generation"),
        CheckConstraint("anchor_seq >= 0", name="ck_context_anchor_seq"),
        CheckConstraint("next_cite >= 1", name="ck_context_next_cite"),
    )

    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True)
    generation: Mapped[int] = mapped_column(Integer, default=0)
    anchor_seq: Mapped[int] = mapped_column(Integer, default=0)
    anchor_through_turn_id: Mapped[int | None] = mapped_column(Integer)
    anchor_json: Mapped[str | None] = mapped_column(Text)
    staged_anchor_json: Mapped[str | None] = mapped_column(Text)
    staged_through_seq: Mapped[int | None] = mapped_column(Integer)
    staged_through_turn_id: Mapped[int | None] = mapped_column(Integer)
    staged_base_tokens: Mapped[int | None] = mapped_column(Integer)
    next_cite: Mapped[int] = mapped_column(Integer, default=1)
    last_prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    cleared_tool_ids_json: Mapped[str] = mapped_column(Text, default="[]")
    updated_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now, onupdate=utc_now)


class ChatContextItem(Base):
    __tablename__ = "chat_context_items"
    __table_args__ = (
        CheckConstraint("seq >= 1", name="ck_context_item_seq"),
        CheckConstraint("role IN ('user','assistant','tool')", name="ck_context_item_role"),
        Index("ix_context_items_turn", "conversation_id", "turn_id"),
        Index("ix_context_items_tool_call", "conversation_id", "tool_call_id"),
    )

    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    turn_id: Mapped[int | None] = mapped_column(ForeignKey("chat_turns.id", ondelete="SET NULL"))
    role: Mapped[str] = mapped_column(Text)
    payload_json: Mapped[str] = mapped_column(Text)
    tool_call_id: Mapped[str | None] = mapped_column(Text)
    tool_name: Mapped[str | None] = mapped_column(Text)
    source_email_ids_json: Mapped[str | None] = mapped_column(Text)
    is_cleared: Mapped[bool] = mapped_column(Boolean, default=False)


class ChatContextSource(Base):
    __tablename__ = "chat_context_sources"
    __table_args__ = (
        CheckConstraint("cite >= 1", name="ck_context_source_cite"),
        UniqueConstraint("conversation_id", "email_id", "uid_validity", "uid", name="uq_context_source_mail"),
    )

    conversation_id: Mapped[str] = mapped_column(
        ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True)
    cite: Mapped[int] = mapped_column(Integer, primary_key=True)
    account_id: Mapped[int] = mapped_column(Integer)
    email_id: Mapped[int] = mapped_column(Integer)
    uid_validity: Mapped[int] = mapped_column(Integer)
    uid: Mapped[int] = mapped_column(Integer)
