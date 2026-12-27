"""Keep the original order of multiple draft links per turn."""
from alembic import op

revision = "c920ab1f40dc"
down_revision = "b6ad823fc1e9"


def upgrade():
    op.execute("""CREATE TABLE next_turn_drafts (
        turn_id INTEGER NOT NULL,
        draft_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        PRIMARY KEY (turn_id, draft_id),
        FOREIGN KEY(turn_id) REFERENCES chat_turns(id) ON DELETE CASCADE,
        FOREIGN KEY(draft_id) REFERENCES email_drafts(id) ON DELETE CASCADE,
        CONSTRAINT uq_draft_position UNIQUE (turn_id, ordinal)
    )""")
    op.execute("INSERT INTO next_turn_drafts SELECT turn_id, draft_id, 1 FROM chat_turn_drafts")
    _swap()


def _swap():
    op.drop_table("chat_turn_drafts")
    op.rename_table("next_turn_drafts", "chat_turn_drafts")
    op.create_index("ix_chat_turn_drafts_draft_id", "chat_turn_drafts", ["draft_id"])


def downgrade():
    if op.get_bind().exec_driver_sql(
        "SELECT 1 FROM chat_turn_drafts GROUP BY turn_id HAVING count(*) > 1 LIMIT 1"
    ).first():
        raise RuntimeError("存在一轮关联多份草稿的记录，无法无损回退")
    op.execute("""CREATE TABLE next_turn_drafts (
        turn_id INTEGER NOT NULL PRIMARY KEY,
        draft_id TEXT NOT NULL,
        FOREIGN KEY(turn_id) REFERENCES chat_turns(id) ON DELETE CASCADE,
        FOREIGN KEY(draft_id) REFERENCES email_drafts(id) ON DELETE CASCADE
    )""")
    op.execute("INSERT INTO next_turn_drafts SELECT turn_id, draft_id FROM chat_turn_drafts")
    _swap()
