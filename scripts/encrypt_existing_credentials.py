"""
Encrypt (or re-key) OpenClaw credentials in the database.

Rollout: after setting CREDENTIAL_ENCRYPTION_KEY(S), run once to encrypt legacy plaintext
rows; then set CREDENTIAL_ALLOW_PLAINTEXT=false. Already-encrypted rows are skipped, so it
is safe to re-run.

Rotation: put the new key FIRST in CREDENTIAL_ENCRYPTION_KEYS (keep the old one after it),
run with --rotate to re-encrypt every row under the new key, then drop the old key.
Back up the database first.

Usage:
    CREDENTIAL_ENCRYPTION_KEYS=new,old python scripts/encrypt_existing_credentials.py [--rotate] [--dry-run]
"""

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy import inspect, text  # noqa: E402

from src.core.crypto import (  # noqa: E402
    configured_keys,
    encrypt_secret,
    is_encrypted,
    needs_rotation,
    rotate_secret,
    validate_encryption_config,
)
from src.core.database import dispose_engine, engine  # noqa: E402

SECRET_COLUMNS = ("private_key_b64", "device_token", "gateway_token")
# Aliased raw labels guarantee we read exactly what is stored
# (fernet prefix or legacy plaintext), independent of ORM type processors.
_RAW_SELECT = ", ".join(f"{col} AS raw_{i}" for i, col in enumerate(SECRET_COLUMNS))


async def main(dry_run: bool, rotate: bool) -> int:
    if not configured_keys():
        print("ERROR: CREDENTIAL_ENCRYPTION_KEY(S) is not set in the environment")
        return 1
    validate_encryption_config()

    async with engine.begin() as conn:
        rows = (await conn.execute(text(f"SELECT instance_uuid, {_RAW_SELECT} FROM instance"))).mappings().all()

        updated = 0
        for row in rows:
            params = {}
            for i, column in enumerate(SECRET_COLUMNS):
                value = row[f"raw_{i}"] or ""
                if not value:
                    continue
                if not is_encrypted(value):
                    params[column] = encrypt_secret(value)
                elif rotate and needs_rotation(value):
                    params[column] = rotate_secret(value)
            if not params:
                continue
            set_clause = ", ".join(f"{col} = :{col}" for col in params)
            print(f"{'would update' if dry_run else 'updating'}: {row['instance_uuid']} ({', '.join(params)})")
            if not dry_run:
                await conn.execute(
                    text(f"UPDATE instance SET {set_clause} WHERE instance_uuid = :uuid"),
                    {**params, "uuid": row["instance_uuid"]},
                )
            updated += 1

        # A queued message may survive the deployment that retires the old key.
        if await conn.run_sync(lambda sync: inspect(sync).has_table("poll_inbox")):
            pending = await conn.execute(text("SELECT provider, event_id, payload FROM poll_inbox"))
            count = 0
            for provider, event_id, payload in pending:
                if is_encrypted(payload) and (not rotate or not needs_rotation(payload)):
                    continue
                count += 1
                if not dry_run:
                    await conn.execute(
                        text(
                            "UPDATE poll_inbox SET payload=:new WHERE provider=:provider AND event_id=:event_id AND payload=:old"
                        ),
                        {"new": rotate_secret(payload), "provider": provider, "event_id": event_id, "old": payload},
                    )
            print(f"Pending messages to re-key: {count}")
        print(f"Done. Rows scanned: {len(rows)}, updated: {updated}, dry_run: {dry_run}")
        return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Report changes without writing")
    parser.add_argument("--rotate", action="store_true", help="Re-encrypt rows not yet under the newest key")
    args = parser.parse_args()

    async def _run() -> int:
        try:
            return await main(args.dry_run, args.rotate)
        finally:
            await dispose_engine()

    sys.exit(asyncio.run(_run()))
