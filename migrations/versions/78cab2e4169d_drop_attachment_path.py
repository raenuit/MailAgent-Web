"""附件位置由固定规则计算，移除冗余路径。"""
from alembic import op
import sqlalchemy as sa

revision = "78cab2e4169d"
down_revision = "5e76c91b22da"


def upgrade():
    op.drop_column("email_attachments", "local_path")


def downgrade():
    # 旧版会将路径为空的记录视为未缓存。
    op.add_column("email_attachments", sa.Column("local_path", sa.Text()))
