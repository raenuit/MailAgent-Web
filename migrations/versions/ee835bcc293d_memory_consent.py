"""原开关只用于本地管理，发送给模型前重新确认目标地址。"""
import sqlalchemy as sa
from alembic import op

revision = "ee835bcc293d"
down_revision = "f462ab8ec130"


def upgrade():
    op.add_column("memory_settings", sa.Column("confirmed_base_url", sa.Text(), nullable=True))
    op.execute("UPDATE memory_settings SET enabled = 0, revision = revision + 1 WHERE enabled = 1")


def downgrade():
    op.drop_column("memory_settings", "confirmed_base_url")
