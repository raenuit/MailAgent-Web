"""首次保存去重，已删除的草稿不接受旧请求重放。"""
from alembic import op
import sqlalchemy as sa

revision = "a3bd427dc810"
down_revision = "7e98ad6b3251"


def upgrade():
    op.create_table(
        "draft_creations",
        sa.Column("request_id", sa.Text(), primary_key=True),
        sa.Column("draft_id", sa.Text(), sa.ForeignKey("email_drafts.id", ondelete="SET NULL")),
    )
    op.create_index("ix_draft_creations_draft_id", "draft_creations", ["draft_id"])


def downgrade():
    op.drop_table("draft_creations")
