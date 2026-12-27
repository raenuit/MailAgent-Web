"""为每封本地邮件分配跨会话稳定的随机引用。"""
from alembic import op

revision = "e178b0ce57d1"
down_revision = "c348ef6187bc"


def upgrade():
    # SQLite 给已有表加列时只能使用常量默认值。原地回填，避免重建父表触发级联删除。
    op.execute("ALTER TABLE emails ADD COLUMN ref TEXT NOT NULL DEFAULT ''")
    op.execute("UPDATE emails SET ref = 'M' || lower(hex(randomblob(8)))")
    op.create_index("ux_emails_ref", "emails", ["ref"], unique=True)
    # 兼容直接执行 SQL 或尚未升级的写入端。
    op.execute("""
        CREATE TRIGGER emails_fill_ref AFTER INSERT ON emails WHEN NEW.ref = ''
        BEGIN
            UPDATE emails SET ref = 'M' || lower(hex(randomblob(8))) WHERE id = NEW.id;
        END
    """)


def downgrade():
    op.execute("DROP TRIGGER emails_fill_ref")
    op.drop_index("ux_emails_ref", table_name="emails")
    op.drop_column("emails", "ref")
