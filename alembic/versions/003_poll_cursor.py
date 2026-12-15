"""Add poll_cursor table (persistent long-poll cursors)

Revision ID: 003
Revises: 002
Create Date: 2026-09-25
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "003"
down_revision: Union[str, None] = "002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "poll_cursor",
        sa.Column("provider", sa.String(length=32), nullable=False),
        sa.Column("cursor", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=True,
        ),
        sa.PrimaryKeyConstraint("provider"),
        comment="Last consumed long-poll cursor per polling provider",
    )


def downgrade() -> None:
    op.drop_table("poll_cursor")
