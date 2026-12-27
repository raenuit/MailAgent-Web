"""Add encrypted style_samples table for AI-initial vs final-sent Dreaming induction."""
from alembic import op
import sqlalchemy as sa

revision = "c8f2b9d01a42"
down_revision = "b7e4a1c92d31"


def upgrade():
    op.create_table(
        "style_samples",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("draft_id", sa.Text(), nullable=False),
        sa.Column("account_id", sa.Integer(),
                  sa.ForeignKey("email_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("is_reply", sa.Boolean(), nullable=False),
        sa.Column("initial_ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("final_ciphertext", sa.LargeBinary(), nullable=True),
        sa.Column("ready_at", sa.Text(), nullable=True),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("dreamed_at", sa.Text(), nullable=True),
        sqlite_autoincrement=True,
    )
    op.create_index("ix_style_samples_draft_id", "style_samples", ["draft_id"], unique=True)


def downgrade():
    op.drop_index("ix_style_samples_draft_id", table_name="style_samples")
    op.drop_table("style_samples")
