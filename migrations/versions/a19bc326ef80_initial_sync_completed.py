"""只有完整核对过当前版本的邮件头后，才使用增量游标。"""
from alembic import op
import sqlalchemy as sa

revision = "a19bc326ef80"
down_revision = "78cab2e4169d"


def upgrade():
    op.add_column("email_sync_states", sa.Column(
        "initial_sync_completed", sa.Boolean(), nullable=False, server_default="0",
    ))


def downgrade():
    op.drop_column("email_sync_states", "initial_sync_completed")
