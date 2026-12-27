"""Per-turn review progress and reversible memory archive."""
from alembic import op
import sqlalchemy as sa

revision = "ef710da390bc"
down_revision = "d12ff54ca1be"


def upgrade():
    op.add_column("memories", sa.Column("archived_at", sa.Text(), nullable=True))
    op.add_column("chat_turns", sa.Column("dream_allowed", sa.Boolean(), nullable=True))
    op.add_column("chat_turns", sa.Column("dreamed_at", sa.Text(), nullable=True))
    op.create_index("ix_dream_pending", "chat_turns", ["dreamed_at", "id"])


def downgrade():
    op.drop_index("ix_dream_pending", table_name="chat_turns")
    op.drop_column("chat_turns", "dreamed_at")
    op.drop_column("chat_turns", "dream_allowed")
    op.drop_column("memories", "archived_at")
