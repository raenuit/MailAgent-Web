"""旧邮件保留原有 message_id，首次回复时再补查。"""
from alembic import op
import sqlalchemy as sa

revision = "c1a48df5b607"
down_revision = "af671ec02c15"

FIELDS = ("reply_from", "reply_to", "in_reply_to", "references_header")


def upgrade():
    for name in FIELDS:
        op.add_column("emails", sa.Column(name, sa.Text(), nullable=True))
    op.add_column("emails", sa.Column("reply_headers_checked", sa.Boolean(),
                                      nullable=False, server_default="0"))


def downgrade():
    op.drop_column("emails", "reply_headers_checked")
    for name in reversed(FIELDS):
        op.drop_column("emails", name)
