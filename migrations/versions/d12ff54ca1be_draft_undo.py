"""Keep only the encrypted snapshot preceding the last AI edit."""
from alembic import op
import sqlalchemy as sa

revision = "d12ff54ca1be"
down_revision = "c920ab1f40dc"


def upgrade():
    op.add_column("email_drafts", sa.Column("undo_ciphertext", sa.LargeBinary(), nullable=True))


def downgrade():
    op.drop_column("email_drafts", "undo_ciphertext")
