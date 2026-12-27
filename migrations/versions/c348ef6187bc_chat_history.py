"""本地多轮问答和有序原信引用。"""
from alembic import op
import sqlalchemy as sa

revision = "c348ef6187bc"
down_revision = "ba31a09dd222"


def upgrade():
    op.create_table('chat_conversations',
        sa.Column('id', sa.Text(), nullable=False),
        sa.Column('title', sa.Text(), nullable=False),
        sa.Column('confirmed_base_url', sa.Text(), nullable=False),
        sa.Column('created_at', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.Text(), nullable=False),
        sa.PrimaryKeyConstraint('id')
    )
    with op.batch_alter_table('chat_conversations', schema=None) as batch_op:
        batch_op.create_index('ix_chat_recent', ['updated_at', 'id'], unique=False)

    op.create_table('chat_conversation_accounts',
        sa.Column('conversation_id', sa.Text(), nullable=False),
        sa.Column('account_id', sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(['account_id'], ['email_accounts.id'], ),
        sa.ForeignKeyConstraint(['conversation_id'], ['chat_conversations.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('conversation_id', 'account_id')
    )
    with op.batch_alter_table('chat_conversation_accounts', schema=None) as batch_op:
        batch_op.create_index('ix_chat_by_account', ['account_id', 'conversation_id'], unique=False)

    op.create_table('chat_turns',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('conversation_id', sa.Text(), nullable=False),
        sa.Column('request_id', sa.Text(), nullable=False),
        sa.Column('question', sa.Text(), nullable=False),
        sa.Column('answer', sa.Text(), nullable=False),
        sa.Column('created_at', sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(['conversation_id'], ['chat_conversations.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('conversation_id', 'request_id', name='uq_chat_request'),
        sqlite_autoincrement=True
    )
    with op.batch_alter_table('chat_turns', schema=None) as batch_op:
        batch_op.create_index('ix_chat_history', ['conversation_id', 'id'], unique=False)

    op.create_table('chat_turn_sources',
        sa.Column('turn_id', sa.Integer(), nullable=False),
        sa.Column('ordinal', sa.Integer(), nullable=False),
        sa.Column('account_id', sa.Integer(), nullable=False),
        sa.Column('email_id', sa.Integer(), nullable=False),
        sa.Column('uid_validity', sa.Integer(), nullable=False),
        sa.Column('uid', sa.Integer(), nullable=False),
        sa.CheckConstraint('ordinal >= 1', name='ck_chat_ordinal'),
        sa.ForeignKeyConstraint(['turn_id'], ['chat_turns.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('turn_id', 'ordinal'),
        sa.UniqueConstraint('turn_id', 'email_id', name='uq_chat_source')
    )
    # 混合账户的问答无法安全拆分。先清除整段会话，再由外键删除问答、范围和来源。
    op.execute("""
        CREATE TRIGGER chat_remove_account BEFORE DELETE ON email_accounts
        BEGIN
          DELETE FROM chat_conversations WHERE id IN (
            SELECT conversation_id FROM chat_conversation_accounts WHERE account_id = OLD.id
          );
        END
    """)


def downgrade():
    op.execute("DROP TRIGGER chat_remove_account")
    op.drop_table("chat_turn_sources")
    op.drop_table("chat_turns")
    op.drop_table("chat_conversation_accounts")
    op.drop_table("chat_conversations")
