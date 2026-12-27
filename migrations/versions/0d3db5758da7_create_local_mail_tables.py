"""create local mail tables

Revision ID: 0d3db5758da7
Revises: 
Create Date: 2026-12-13 21:57:05.095389

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '0d3db5758da7'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table('email_accounts',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('provider', sa.Text(), nullable=False),
        sa.Column('email', sa.Text(), nullable=False),
        sa.Column('account_key', sa.Text(), nullable=False),
        sa.Column('auth_type', sa.Text(), nullable=False),
        sa.Column('credential_ciphertext', sa.LargeBinary(), nullable=False),
        sa.Column('status', sa.Text(), server_default='active', nullable=False),
        sa.Column('binding_version', sa.Integer(), server_default='1', nullable=False),
        sa.Column('created_at', sa.Text(), nullable=False),
        sa.Column('updated_at', sa.Text(), nullable=False),
        sa.CheckConstraint("status IN ('active', 'paused', 'auth_required')", name='ck_account_status'),
        sa.CheckConstraint("typeof(binding_version) = 'integer' AND binding_version > 0", name='ck_account_version'),
        sa.CheckConstraint("typeof(credential_ciphertext) = 'blob' AND length(credential_ciphertext) > 0", name='ck_account_credential'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('provider', 'account_key', name='uq_account_provider_key'),
        sqlite_autoincrement=True
    )
    op.create_table('email_sync_states',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('last_uid', sa.Integer(), server_default='0', nullable=False),
        sa.Column('oldest_uid', sa.Integer(), nullable=True),
        sa.Column('last_synced_at', sa.Text(), nullable=False),
        sa.Column('email_account_id', sa.Integer(), nullable=False),
        sa.Column('folder', sa.Text(), server_default='INBOX', nullable=False),
        sa.Column('uid_validity', sa.Integer(), nullable=False),
        sa.CheckConstraint("oldest_uid IS NULL OR (typeof(oldest_uid) = 'integer' AND oldest_uid BETWEEN 1 AND last_uid)", name='ck_sync_oldest'),
        sa.CheckConstraint("typeof(last_uid) = 'integer' AND last_uid BETWEEN 0 AND 4294967295", name='ck_sync_last'),
        sa.CheckConstraint("typeof(uid_validity) = 'integer' AND uid_validity BETWEEN 1 AND 4294967295", name='ck_sync_version'),
        sa.CheckConstraint('(last_uid = 0) = (oldest_uid IS NULL)', name='ck_sync_empty'),
        sa.ForeignKeyConstraint(['email_account_id'], ['email_accounts.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email_account_id', 'folder', name='uq_sync_account_folder')
    )
    op.create_table('emails',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('uid', sa.Integer(), nullable=False),
        sa.Column('message_id', sa.Text(), nullable=True),
        sa.Column('subject', sa.Text(), nullable=True),
        sa.Column('sender', sa.Text(), nullable=True),
        sa.Column('recipients', sa.Text(), server_default='[]', nullable=False),
        sa.Column('received_at', sa.Text(), nullable=False),
        sa.Column('created_at', sa.Text(), nullable=False),
        sa.Column('body_error', sa.Text(), nullable=True),
        sa.Column('email_account_id', sa.Integer(), nullable=False),
        sa.Column('folder', sa.Text(), server_default='INBOX', nullable=False),
        sa.Column('uid_validity', sa.Integer(), nullable=False),
        sa.CheckConstraint("body_error IN ('too_large', 'missing', 'parse_error')", name='ck_email_body_error'),
        sa.CheckConstraint("json_valid(recipients) AND json_type(recipients) = 'array'", name='ck_email_recipients'),
        sa.CheckConstraint("typeof(uid) = 'integer' AND uid BETWEEN 1 AND 4294967295", name='ck_email_uid'),
        sa.CheckConstraint("typeof(uid_validity) = 'integer' AND uid_validity BETWEEN 1 AND 4294967295", name='ck_email_version'),
        sa.ForeignKeyConstraint(['email_account_id'], ['email_accounts.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('email_account_id', 'folder', 'uid_validity', 'uid', name='uq_emails_imap_key'),
        sqlite_autoincrement=True
    )
    order = [sa.text("received_at DESC"), sa.text("id DESC")]
    op.create_index("ix_emails_inbox", "emails", order)
    op.create_index("ix_emails_account_inbox", "emails", ["email_account_id", *order])

    op.create_table('email_bodies',
        sa.Column('email_id', sa.Integer(), autoincrement=False, nullable=False),
        sa.Column('body_text', sa.Text(), nullable=False),
        sa.Column('created_at', sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(['email_id'], ['emails.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('email_id')
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_table('email_bodies')
    op.drop_table('emails')
    op.drop_table('email_sync_states')
    op.drop_table('email_accounts')
