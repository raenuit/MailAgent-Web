"""记录邮件结构检查结果和附件索引。"""
from alembic import op
import sqlalchemy as sa

revision = "5e76c91b22da"
down_revision = "0d3db5758da7"


def upgrade():
    op.add_column("emails", sa.Column("parts_checked", sa.Integer(), nullable=False, server_default="0"))
    op.create_table(
        "email_attachments",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("email_id", sa.Integer(), sa.ForeignKey("emails.id", ondelete="CASCADE"), nullable=False),
        sa.Column("part_id", sa.Text(), nullable=False),
        sa.Column("filename", sa.Text(), nullable=False),
        sa.Column("content_type", sa.Text(), nullable=False),
        sa.Column("encoding", sa.Text(), nullable=False),
        sa.Column("size_bytes", sa.Integer(), nullable=False),
        sa.Column("local_path", sa.Text()),
        sa.Column("downloaded_at", sa.Text()),
        sa.Column("created_at", sa.Text(), nullable=False),
        sa.UniqueConstraint("email_id", "part_id", name="uq_attachment_part"),
        sa.CheckConstraint("size_bytes >= 0", name="ck_attachment_size"),
        sqlite_autoincrement=True,
    )


def downgrade():
    op.drop_table("email_attachments")
    op.drop_column("emails", "parts_checked")
