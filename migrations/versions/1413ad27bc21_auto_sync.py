"""每个邮箱独立记录同步间隔，0 表示关闭。"""
from alembic import op
import sqlalchemy as sa

revision = "1413ad27bc21"
down_revision = "a19bc326ef80"


def upgrade():
    op.add_column("email_accounts", sa.Column(
        "auto_sync_minutes", sa.Integer(),
        sa.CheckConstraint("typeof(auto_sync_minutes) = 'integer' AND auto_sync_minutes BETWEEN 0 AND 1440"),
        nullable=False, server_default="0",
    ))


def downgrade():
    op.drop_column("email_accounts", "auto_sync_minutes")
