"""全局模型设置和邮箱授权。无授权记录即关闭。"""
import sqlalchemy as sa
from alembic import op

revision = "ba31a09dd222"
down_revision = "99db65c84daf"


def upgrade():
    op.create_table(
        "model_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("revision", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("key_ciphertext", sa.LargeBinary(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_model_singleton"),
    )
    op.create_table(
        "ai_grants",
        sa.Column("account_id", sa.Integer(), sa.ForeignKey("email_accounts.id", ondelete="CASCADE"),
                  primary_key=True),
        sa.Column("settings_id", sa.Integer(), sa.ForeignKey("model_settings.id", ondelete="CASCADE"),
                  nullable=False),
    )


def downgrade():
    op.drop_table("ai_grants")
    op.drop_table("model_settings")
