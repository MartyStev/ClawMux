"""Store pending poll events atomically with the cursor."""

import sqlalchemy as sa

from alembic import op

revision = "005"
down_revision = "004"


def upgrade() -> None:
    op.create_table(
        "poll_inbox",
        sa.Column("provider", sa.String(32), primary_key=True),
        sa.Column("event_id", sa.BigInteger(), primary_key=True),
        sa.Column("payload", sa.Text(), nullable=False),
        sa.Column("lease_until", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("owner", sa.String(36), nullable=False, server_default=""),
    )


def downgrade() -> None:
    op.drop_table("poll_inbox")
