"""每个会话一份增量摘要。"""
from alembic import op
import sqlalchemy as sa

revision = "b90db5f7aa12"
down_revision = "e178b0ce57d1"


def upgrade():
    op.create_table(
        "chat_summaries",
        sa.Column("conversation_id", sa.Text(), sa.ForeignKey("chat_conversations.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("through_turn_id", sa.Integer(), nullable=False),
        sa.Column("summary_json", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
    )


def downgrade():
    op.drop_table("chat_summaries")
