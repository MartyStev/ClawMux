"""Schema hardening: NOT NULL timestamps, CHECK constraints, redundant indexes, RESTRICT FK

Revision ID: 004
Revises: 003
Create Date: 2026-10-04
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "004"
down_revision: str | None = "003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_PROVIDERS = ("mattermost", "telegram", "bitrix", "slack", "vk_teams", "teams")
_POLLING_PROVIDERS = ("telegram", "vk_teams")

_TIMESTAMPS = (
    ("instance", "created_at"),
    ("app_user", "created_at"),
    ("user_identity", "created_at"),
    ("user_instance", "assigned_at"),
    ("user_channel", "updated_at"),
    ("poll_cursor", "updated_at"),
    ("mapping_state", "updated_at"),
)

_INSTANCE_COMMENTS = {
    "instance_uuid": (
        "Container/directory UUID (openclaw-gw-<UUID>)",
        "UUID контейнера/директории (openclaw-gw-<UUID>)",
    ),
    "private_key_b64": (
        "Ed25519 private key, base64url no padding (encrypted at rest)",
        "Ed25519 private key, base64url no padding",
    ),
    "device_token": ("Operator token from paired.json (encrypted at rest)", "Operator token from paired.json"),
    "gateway_token": (
        "OPENCLAW_GATEWAY_TOKEN for this instance (encrypted at rest)",
        "OPENCLAW_GATEWAY_TOKEN for this instance",
    ),
}


def _in_list(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def upgrade() -> None:
    # Timestamps: backfill, then enforce what the models already declare.
    for table, column in _TIMESTAMPS:
        op.execute(sa.text(f"UPDATE {table} SET {column} = now() WHERE {column} IS NULL"))
        op.alter_column(
            table,
            column,
            existing_type=sa.DateTime(timezone=True),
            existing_server_default=sa.text("now()"),
            nullable=False,
        )

    # Redundant / unused indexes: uq_user_identity_user_provider already leads with user_id,
    # app_user_external_user_id_key already enforces uniqueness, nothing queries instance_url.
    op.drop_index("ix_user_identity_user_id", table_name="user_identity")
    op.drop_index("ix_app_user_external_user_id", table_name="app_user")
    op.drop_index("ix_instance_url", table_name="instance")

    # Decommissioning an instance must be explicit, not a silent loss of a user's binding.
    op.drop_constraint("user_instance_instance_uuid_fkey", "user_instance", type_="foreignkey")
    op.create_foreign_key(
        "user_instance_instance_uuid_fkey",
        "user_instance",
        "instance",
        ["instance_uuid"],
        ["instance_uuid"],
        ondelete="RESTRICT",
    )

    op.create_check_constraint("ck_user_identity_provider", "user_identity", _in_list("provider", _PROVIDERS))
    op.create_check_constraint("ck_user_channel_provider", "user_channel", _in_list("provider", _PROVIDERS))
    op.create_check_constraint("ck_poll_cursor_provider", "poll_cursor", _in_list("provider", _POLLING_PROVIDERS))
    op.create_check_constraint("ck_poll_cursor_nonneg", "poll_cursor", "cursor >= 0")
    op.create_check_constraint("ck_mapping_state_singleton", "mapping_state", "id = 1")

    for column, (new, old) in _INSTANCE_COMMENTS.items():
        op.alter_column("instance", column, existing_comment=old, comment=new)
    op.create_table_comment("user_identity", "Provider identities for router users")


def downgrade() -> None:
    op.drop_table_comment("user_identity", existing_comment="Provider identities for router users")
    for column, (new, old) in _INSTANCE_COMMENTS.items():
        op.alter_column("instance", column, existing_comment=new, comment=old)

    op.drop_constraint("ck_mapping_state_singleton", "mapping_state", type_="check")
    op.drop_constraint("ck_poll_cursor_nonneg", "poll_cursor", type_="check")
    op.drop_constraint("ck_poll_cursor_provider", "poll_cursor", type_="check")
    op.drop_constraint("ck_user_channel_provider", "user_channel", type_="check")
    op.drop_constraint("ck_user_identity_provider", "user_identity", type_="check")

    op.drop_constraint("user_instance_instance_uuid_fkey", "user_instance", type_="foreignkey")
    op.create_foreign_key(
        "user_instance_instance_uuid_fkey",
        "user_instance",
        "instance",
        ["instance_uuid"],
        ["instance_uuid"],
        ondelete="CASCADE",
    )

    op.create_index("ix_instance_url", "instance", ["instance_url"], unique=False)
    op.create_index("ix_app_user_external_user_id", "app_user", ["external_user_id"], unique=True)
    op.create_index("ix_user_identity_user_id", "user_identity", ["user_id"], unique=False)

    for table, column in reversed(_TIMESTAMPS):
        op.alter_column(
            table,
            column,
            existing_type=sa.DateTime(timezone=True),
            existing_server_default=sa.text("now()"),
            nullable=True,
        )
