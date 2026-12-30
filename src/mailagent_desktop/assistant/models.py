from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Index, Integer, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from mailagent_desktop.storage.database import Base, UTCText, utc_now


class ModelSettings(Base):
    __tablename__ = "model_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_model_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    revision: Mapped[str] = mapped_column(Text)
    base_url: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    key_ciphertext: Mapped[bytes] = mapped_column(deferred=True)


class ChatConversation(Base):
    __tablename__ = "chat_conversations"
    __table_args__ = (Index("ix_chat_recent", "updated_at", "id"),)

    id: Mapped[str] = mapped_column(Text, primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    confirmed_base_url: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)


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
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)


class ChatContextState(Base):
    __tablename__ = "chat_context_state"
    __table_args__ = (
        CheckConstraint("generation >= 0", name="ck_context_generation"),
        CheckConstraint("anchor_seq >= 0", name="ck_context_anchor_seq"),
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
    is_cleared: Mapped[bool] = mapped_column(Boolean, default=False)


class DigestSettings(Base):
    __tablename__ = "digest_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_digest_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    time_hhmm: Mapped[str] = mapped_column(Text, default="09:00")
    catch_up: Mapped[bool] = mapped_column(Boolean, default=True)
    prompt: Mapped[str] = mapped_column(Text)
    last_run_date: Mapped[str | None] = mapped_column(Text)
    last_run_at: Mapped[datetime | None] = mapped_column(UTCText)
    last_status: Mapped[str | None] = mapped_column(Text)
    last_error: Mapped[str | None] = mapped_column(Text)
    last_conversation_id: Mapped[str | None] = mapped_column(Text)
    seen_conversation_id: Mapped[str | None] = mapped_column(Text)
    updated_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now, onupdate=utc_now)
