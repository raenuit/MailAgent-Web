"""Add staged pre-warm compaction columns to chat_context_state."""
from alembic import op
import sqlalchemy as sa

revision = "e1b7c4a9f502"
down_revision = "d9a4c7e1b203"


def upgrade():
    op.add_column("chat_context_state", sa.Column("staged_anchor_json", sa.Text(), nullable=True))
    op.add_column("chat_context_state", sa.Column("staged_through_seq", sa.Integer(), nullable=True))
    op.add_column("chat_context_state", sa.Column("staged_through_turn_id", sa.Integer(), nullable=True))
    op.add_column("chat_context_state", sa.Column("staged_base_tokens", sa.Integer(), nullable=True))


def downgrade():
    with op.batch_alter_table("chat_context_state") as batch_op:
        batch_op.drop_column("staged_base_tokens")
        batch_op.drop_column("staged_through_turn_id")
        batch_op.drop_column("staged_through_seq")
        batch_op.drop_column("staged_anchor_json")
