"""聊天仅持有本地草稿引用，删除一方不删除另一方。"""
import sqlalchemy as sa
from alembic import op

revision = "b6ad823fc1e9"
down_revision = "a3bd427dc810"


def upgrade():
    # 独立关联表避免重建 chat_turns 时级联清除历史原信。
    op.create_table(
        "chat_turn_drafts",
        sa.Column("turn_id", sa.Integer(), sa.ForeignKey("chat_turns.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("draft_id", sa.Text(), sa.ForeignKey("email_drafts.id", ondelete="CASCADE"), nullable=False),
    )
    op.create_index("ix_chat_turn_drafts_draft_id", "chat_turn_drafts", ["draft_id"])


def downgrade():
    op.drop_table("chat_turn_drafts")
