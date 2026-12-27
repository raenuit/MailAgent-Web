"""Add unified conversation context state, append-only items, and session cite map."""
from alembic import op
import sqlalchemy as sa

revision = "b7e4a1c92d31"
down_revision = "a3f1c2d47b90"


def upgrade():
    op.create_table(
        "chat_context_state",
        sa.Column("conversation_id", sa.Text(),
                  sa.ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("generation", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("anchor_seq", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("anchor_through_turn_id", sa.Integer(), nullable=True),
        sa.Column("anchor_json", sa.Text(), nullable=True),
        sa.Column("next_cite", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("last_prompt_tokens", sa.Integer(), nullable=True),
        sa.Column("cleared_tool_ids_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.CheckConstraint("generation >= 0", name="ck_context_generation"),
        sa.CheckConstraint("anchor_seq >= 0", name="ck_context_anchor_seq"),
        sa.CheckConstraint("next_cite >= 1", name="ck_context_next_cite"),
    )
    op.create_table(
        "chat_context_items",
        sa.Column("conversation_id", sa.Text(),
                  sa.ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("seq", sa.Integer(), primary_key=True),
        sa.Column("turn_id", sa.Integer(),
                  sa.ForeignKey("chat_turns.id", ondelete="SET NULL"), nullable=True),
        sa.Column("role", sa.Text(), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("tool_call_id", sa.Text(), nullable=True),
        sa.Column("tool_name", sa.Text(), nullable=True),
        sa.Column("source_email_ids_json", sa.Text(), nullable=True),
        sa.Column("is_cleared", sa.Boolean(), nullable=False, server_default="0"),
        sa.CheckConstraint("seq >= 1", name="ck_context_item_seq"),
        sa.CheckConstraint("role IN ('user','assistant','tool')", name="ck_context_item_role"),
    )
    op.create_index("ix_context_items_turn", "chat_context_items", ["conversation_id", "turn_id"])
    op.create_index("ix_context_items_tool_call", "chat_context_items", ["conversation_id", "tool_call_id"])
    op.create_table(
        "chat_context_sources",
        sa.Column("conversation_id", sa.Text(),
                  sa.ForeignKey("chat_conversations.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("cite", sa.Integer(), primary_key=True),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("email_id", sa.Integer(), nullable=False),
        sa.Column("uid_validity", sa.Integer(), nullable=False),
        sa.Column("uid", sa.Integer(), nullable=False),
        sa.CheckConstraint("cite >= 1", name="ck_context_source_cite"),
        sa.UniqueConstraint("conversation_id", "email_id", "uid_validity", "uid", name="uq_context_source_mail"),
    )


def downgrade():
    op.drop_table("chat_context_sources")
    op.drop_table("chat_context_items")
    op.drop_table("chat_context_state")
