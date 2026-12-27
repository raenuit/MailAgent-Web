"""用户全局长期记忆，独立于邮箱和会话。"""
from alembic import op
import sqlalchemy as sa

revision = "ca734e20d514"
down_revision = "b90db5f7aa12"


def upgrade():
    op.create_table(
        "memories",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("title", sa.Text(), nullable=False),
        sa.Column("category", sa.Text(), nullable=False),
        sa.Column("content", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("revision >= 1", name="ck_memory_revision"),
        sqlite_autoincrement=True,
    )


def downgrade():
    op.drop_table("memories")
