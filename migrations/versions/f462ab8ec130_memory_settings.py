"""本机长期记忆开关，升级时默认关闭。"""
from alembic import op
import sqlalchemy as sa

revision = "f462ab8ec130"
down_revision = "ca734e20d514"


def upgrade():
    settings = op.create_table(
        "memory_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_memory_settings_singleton"),
    )
    op.bulk_insert(settings, [{"id": 1, "enabled": False, "revision": 1}])


def downgrade():
    op.drop_table("memory_settings")
