"""Drop legacy chat_summaries table superseded by chat_context_state.anchor_json."""
from alembic import op
import sqlalchemy as sa

revision = "d9a4c7e1b203"
down_revision = "c8f2b9d01a42"


def upgrade():
    op.drop_table("chat_summaries")


def downgrade():
    op.create_table(
        "chat_summaries",
        sa.Column("conversation_id", sa.Text(),
                  sa.ForeignKey("chat_conversations.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("through_turn_id", sa.Integer(), nullable=False),
        sa.Column("summary_json", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.Integer(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
    )
