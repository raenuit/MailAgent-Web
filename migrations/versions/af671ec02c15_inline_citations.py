"""只存文字偏移和本轮来源序号。旧问答保留 NULL。"""
from alembic import op
import sqlalchemy as sa

revision = "af671ec02c15"
down_revision = "ee835bcc293d"


def upgrade():
    op.add_column("chat_turns", sa.Column("citation_offsets", sa.Text(), nullable=True))


def downgrade():
    op.drop_column("chat_turns", "citation_offsets")
