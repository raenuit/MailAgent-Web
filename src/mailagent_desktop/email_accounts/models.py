from datetime import datetime

from sqlalchemy import CheckConstraint, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from mailagent_desktop.storage.database import Base, UTCText, utc_now


class EmailAccount(Base):
    __tablename__ = "email_accounts"
    __table_args__ = (
        UniqueConstraint("provider", "account_key", name="uq_account_provider_key"),
        CheckConstraint("typeof(credential_ciphertext) = 'blob' AND length(credential_ciphertext) > 0",
                        name="ck_account_credential"),
        CheckConstraint("status IN ('active', 'paused', 'auth_required')", name="ck_account_status"),
        CheckConstraint("typeof(binding_version) = 'integer' AND binding_version > 0",
                        name="ck_account_version"),
        {"sqlite_autoincrement": True},
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    provider: Mapped[str] = mapped_column(Text)
    email: Mapped[str] = mapped_column(Text)
    account_key: Mapped[str] = mapped_column(Text)
    auth_type: Mapped[str] = mapped_column(Text)
    credential_ciphertext: Mapped[bytes] = mapped_column(deferred=True)
    status: Mapped[str] = mapped_column(Text, server_default="active")
    binding_version: Mapped[int] = mapped_column(server_default="1")
    created_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now)
    updated_at: Mapped[datetime] = mapped_column(UTCText, default=utc_now, onupdate=utc_now)
