from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, ForeignKey, Integer, LargeBinary, Text
from sqlalchemy.orm import Mapped, mapped_column

from mailagent_desktop.storage.database import Base, UTCText, utc_now


class Memory(Base):
    __tablename__ = "memories"
    __table_args__ = (
        CheckConstraint("revision >= 1", name="ck_memory_revision"),
        # 删除末条后也不复用 ID，防止旧编辑误改新记录。
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    title: Mapped[str] = mapped_column(Text)
    category: Mapped[str] = mapped_column(Text)
    content: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(Text)
    archived_at: Mapped[datetime | None] = mapped_column(UTCText)
    revision: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)


class MemorySettings(Base):
    __tablename__ = "memory_settings"
    __table_args__ = (CheckConstraint("id = 1", name="ck_memory_settings_singleton"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    enabled: Mapped[bool]
    confirmed_base_url: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[int]


class StyleSample(Base):
    """AI 初稿与最终发送终稿的加密对照样本；经 Dreaming 审核后删除。"""
    __tablename__ = "style_samples"
    __table_args__ = ({"sqlite_autoincrement": True},)

    id: Mapped[int] = mapped_column(primary_key=True)
    draft_id: Mapped[str] = mapped_column(Text, unique=True, index=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("email_accounts.id", ondelete="CASCADE"))
    is_reply: Mapped[bool] = mapped_column(Boolean)
    initial_ciphertext: Mapped[bytes] = mapped_column(LargeBinary, deferred=True)
    final_ciphertext: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)
    ready_at: Mapped[datetime | None] = mapped_column(UTCText)
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)
    dreamed_at: Mapped[datetime | None] = mapped_column(UTCText)
