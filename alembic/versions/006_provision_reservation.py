"""Reserve provisioning capacity before contacting the orchestrator."""

import sqlalchemy as sa

from alembic import op

revision = "006"
down_revision = "005"


def upgrade() -> None:
    op.create_table(
        "provision_reservation",
        sa.Column("user_id", sa.String(64), primary_key=True),
        sa.Column("owner", sa.String(36), nullable=False),
        sa.Column("expires_at", sa.BigInteger(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("provision_reservation")
