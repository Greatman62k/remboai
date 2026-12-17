"""Migration CLI: apply pending migrations, show status, or roll back the
most recently applied migration.

Usage:
    python scripts/migrate.py up
    python scripts/migrate.py status
    python scripts/migrate.py down

The database URL comes from the normal settings (DATABASE_URL in .env or
the environment). The web process also applies pending migrations at
startup; this CLI is for operators who need status or rollback.
"""
import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import db
from app.config import get_settings


async def _run(command: str) -> int:
    pool = await db.make_pool(get_settings().database_url)
    try:
        if command == "up":
            applied = await db.migrate(pool)
            for name in applied:
                print(f"applied {name}")
            if not applied:
                print("already up to date")
            return 0
        if command == "status":
            for name, done in await db.migration_status(pool):
                print(f"{'applied' if done else 'pending'} {name}")
            return 0
        try:
            name = await db.rollback_last(pool)
        except LookupError as e:
            print(f"cannot roll back: {e}", file=sys.stderr)
            return 2
        print(f"rolled back {name}")
        return 0
    finally:
        await pool.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["up", "status", "down"])
    args = parser.parse_args()
    return asyncio.run(_run(args.command))


if __name__ == "__main__":
    sys.exit(main())
