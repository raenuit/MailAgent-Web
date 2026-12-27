"""页面打开时同步，移除旧的定时间隔，保留账户和邮件。"""
from alembic import op
import sqlalchemy as sa

revision = "99db65c84daf"
down_revision = "1413ad27bc21"


def upgrade():
    op.drop_column("email_accounts", "auto_sync_minutes")


def downgrade():
    op.add_column("email_accounts", sa.Column(
        "auto_sync_minutes", sa.Integer(),
        sa.CheckConstraint("typeof(auto_sync_minutes) = 'integer' AND auto_sync_minutes BETWEEN 0 AND 1440"),
        nullable=False, server_default="0",
    ))
