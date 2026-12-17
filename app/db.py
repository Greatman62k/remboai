from pathlib import Path
import logging
import time
import asyncpg

from .names import LABEL

log = logging.getLogger("rembo.db")

MIGRATIONS = Path(__file__).resolve().parent.parent / "migrations"

MIN_POOL = 3


async def _no_reset(conn) -> None:
    """asyncpg's default reset sends `pg_advisory_unlock_all(); CLOSE ALL; UNLISTEN *; RESET ALL;` every time a connection returns to the
    pool: a whole extra round trip for each query the app makes (5.5 ms against 2.7 ms at a 2 ms database round trip). Nothing here keeps
    session state, and tests/test_performance_fixes.py fails if something starts to. asyncpg still rolls back an open transaction itself.
    The migration lock is session-level and is released explicitly in migrate()."""


async def make_pool(dsn: str, max_size: int = 10) -> asyncpg.Pool:
    max_size = max(MIN_POOL, int(max_size))
    async def init(conn):
        import json
        def _enc(v):
            if isinstance(v, str):
                return v
            return json.dumps(v)
        await conn.set_type_codec("jsonb", encoder=_enc, decoder=lambda x: __import__("json").loads(x) if isinstance(x, str) else x, schema="pg_catalog")
    try:
        return await asyncpg.create_pool(dsn, min_size=1, max_size=max_size, init=init, reset=_no_reset)
    except Exception:
        log.warning("connection pool without the jsonb codec: jsonb columns will come back as strings")
        return await asyncpg.create_pool(dsn, min_size=1, max_size=max_size, reset=_no_reset)

async def migrate(pool: asyncpg.Pool, directory: Path = MIGRATIONS) -> list[str]:
    applied_now: list[str] = []
    async with pool.acquire() as con:
        await con.execute("SELECT pg_advisory_lock(hashtext('remboai:migrations'))")
        try:
            await _migrate_locked(con, directory, applied_now)
        finally:
            await con.execute("SELECT pg_advisory_unlock(hashtext('remboai:migrations'))")
    return applied_now


async def _migrate_locked(con: asyncpg.Connection, directory: Path, applied_now: list[str]) -> None:
    await con.execute("CREATE TABLE IF NOT EXISTS schema_migrations (name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())")
    done = {r["name"] for r in await con.fetch("SELECT name FROM schema_migrations")}
    for f in sorted(directory.glob("*.sql")):
        if f.name in done:
            continue
        async with con.transaction():
            await con.execute(f.read_text())
            await con.execute("INSERT INTO schema_migrations (name) VALUES ($1)", f.name)
        applied_now.append(f.name)


def down_path_for(directory: Path, name: str) -> Path:
    """Where the rollback SQL for migration `name` lives (migrations/down/)."""
    return directory / "down" / (name.removesuffix(".sql") + ".down.sql")


async def migration_status(pool: asyncpg.Pool, directory: Path = MIGRATIONS) -> list[tuple[str, bool]]:
    """(migration name, applied?) for every migration file, in apply order."""
    try:
        done = {r["name"] for r in await pool.fetch("SELECT name FROM schema_migrations")}
    except asyncpg.UndefinedTableError:
        done = set()
    return [(f.name, f.name in done) for f in sorted(directory.glob("*.sql"))]


async def rollback_last(pool: asyncpg.Pool, directory: Path = MIGRATIONS) -> str:
    """Roll back the most recently applied migration using its down file.

    Raises LookupError when nothing is applied or the migration has no down
    file (older migrations are forward-only; see migrations/down/README.md)."""
    async with pool.acquire() as con:
        await con.execute("SELECT pg_advisory_lock(hashtext('remboai:migrations'))")
        try:
            try:
                row = await con.fetchrow(
                    "SELECT name FROM schema_migrations ORDER BY applied_at DESC, name DESC LIMIT 1")
            except asyncpg.UndefinedTableError:
                row = None
            if row is None:
                raise LookupError("no migrations applied; nothing to roll back")
            name = row["name"]
            path = down_path_for(directory, name)
            if not path.exists():
                raise LookupError(
                    f"no down migration for {name} (expected {path}); that migration is forward-only")
            async with con.transaction():
                await con.execute(path.read_text())
                await con.execute("DELETE FROM schema_migrations WHERE name=$1", name)
            return name
        finally:
            await con.execute("SELECT pg_advisory_unlock(hashtext('remboai:migrations'))")


_SALON_SQL = "SELECT id::text AS id, " + LABEL + " AS name, wa_phone_number_id, wa_business_number, owner_wa_id, wa_access_token, timezone, deposit_kes, open_hours, walk_in_policy, tg_bot_id, active FROM salons WHERE wa_phone_number_id = $1"
_salon_cache: dict[str, tuple[float, dict | None]] = {}

def clear_salon_cache(phone_number_id: str | None = None) -> None:
    if phone_number_id is None:
        _salon_cache.clear()
    else:
        _salon_cache.pop(phone_number_id, None)

async def salon_by_phone_id(pool: asyncpg.Pool, phone_number_id: str, settings=None) -> dict | None:
    hit = _salon_cache.get(phone_number_id)
    if hit and hit[0] > time.monotonic():
        return hit[1]
    row = await pool.fetchrow(_SALON_SQL, phone_number_id)
    salon = dict(row) if row else None
    if salon is not None:
        if settings is None:
            from .config import get_settings
            settings = get_settings()
        try:
            from .token_crypto import decrypt_salon_tokens
            salon = decrypt_salon_tokens(salon, settings)
        except Exception:
            log.warning("stored tokens for salon %s cannot be decrypted; using the platform token", salon.get("id"))
            salon["wa_access_token"] = None
    _salon_cache[phone_number_id] = (time.monotonic() + 60, salon)
    return salon
