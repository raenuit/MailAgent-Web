"""本机加密草稿，每封原信至多一份。"""
from alembic import op
import sqlalchemy as sa

revision = "7e98ad6b3251"
down_revision = "c1a48df5b607"


def upgrade():
    op.create_table(
        "email_drafts",
        sa.Column("id", sa.Text(), primary_key=True),
        sa.Column("email_account_id", sa.Integer(), sa.ForeignKey("email_accounts.id", ondelete="CASCADE")),
        sa.Column("binding_version", sa.Integer()),
        sa.Column("is_reply", sa.Boolean(), nullable=False),
        sa.Column("original_email_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="SET NULL")),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.Text(), nullable=False),
        sa.UniqueConstraint("original_email_id", name="uq_draft_original"),
        sa.CheckConstraint("version >= 1", name="ck_draft_version"),
        sa.CheckConstraint(
            "(email_account_id IS NULL AND binding_version IS NULL) OR "
            "(email_account_id IS NOT NULL AND binding_version IS NOT NULL AND binding_version >= 1)",
            name="ck_draft_binding"),
        sa.CheckConstraint(
            "(is_reply = 0 AND original_email_id IS NULL) OR "
            "(is_reply = 1 AND email_account_id IS NOT NULL)", name="ck_draft_kind"),
        sa.CheckConstraint("typeof(ciphertext) = 'blob' AND length(ciphertext) > 0",
                           name="ck_draft_ciphertext"),
    )
    order = [sa.text("updated_at DESC"), sa.text("id DESC")]
    op.create_index("ix_drafts_updated", "email_drafts", order)
    op.create_index("ix_drafts_account", "email_drafts", ["email_account_id", *order])


def downgrade():
    op.drop_table("email_drafts")
