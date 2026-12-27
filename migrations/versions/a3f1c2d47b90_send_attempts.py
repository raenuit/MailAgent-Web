"""Keep attempt metadata even after an accepted draft is removed."""
from alembic import op
import sqlalchemy as sa

revision = "a3f1c2d47b90"
down_revision = "ef710da390bc"


def upgrade():
    op.create_table("send_attempts",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("draft_id", sa.Text(), nullable=False),
        sa.Column("draft_version", sa.Integer(), nullable=False),
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("email_accounts.id", ondelete="CASCADE"), nullable=False),
        sa.Column("binding_version", sa.Integer(), nullable=False),
        sa.Column("idempotency_key", sa.Text(), nullable=False, unique=True),
        sa.Column("message_id", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("error_message", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("finished_at", sa.Text()),
        sa.CheckConstraint("status IN ('sending','accepted','failed','unknown')", name="ck_send_status"))
    op.create_index("ix_attempt_draft", "send_attempts", ["draft_id", "id"])


def downgrade():
    op.drop_table("send_attempts")
