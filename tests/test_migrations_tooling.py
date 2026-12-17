"""Migration status/rollback tooling: down-file conventions without a
database, plus a full up/down/up round trip when TEST_DATABASE_URL is set."""
import asyncio
import os
from pathlib import Path

import pytest

from app import db

DSN = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DSN, reason="needs TEST_DATABASE_URL")
MIGRATIONS = Path("migrations")


def test_down_files_exist_for_latest_migrations():
    for name in ("049_glance_transcription_quota.sql", "050_walk_in_policy.sql",
                 "051_glance_pairing_confirmations.sql", "052_platform_customer_test_mode.sql"):
        path = db.down_path_for(MIGRATIONS, name)
        assert path.is_file(), path
        assert path.read_text().strip().endswith(";")
        assert name in (MIGRATIONS / path.name.replace(".down.sql", ".sql")).name


def test_down_files_are_not_picked_up_as_forward_migrations():
    names = {f.name for f in MIGRATIONS.glob("*.sql")}
    assert names == {f.name for f in MIGRATIONS.glob("*.sql") if "down" not in f.parts}
    assert not any(name.endswith(".down.sql") for name in names)
    assert len(names) >= 52


def test_down_path_for_maps_names():
    assert db.down_path_for(MIGRATIONS, "052_x.sql") == MIGRATIONS / "down" / "052_x.down.sql"


def test_migrate_cli_help_mentions_commands(capsys, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("migrate_cli", Path("scripts/migrate.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr("sys.argv", ["migrate.py", "--help"])
    with pytest.raises(SystemExit) as exc:
        module.main()
    assert exc.value.code == 0
    out = capsys.readouterr().out
    for word in ("up", "status", "down"):
        assert word in out


@needs_db
def test_status_and_rollback_round_trip():
    async def run():
        pool = await db.make_pool(DSN)
        try:
            await pool.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
            assert await db.migration_status(pool)
            assert all(not done for _, done in await db.migration_status(pool))
            with pytest.raises(LookupError):
                await db.rollback_last(pool)
            await db.migrate(pool)
            assert all(done for _, done in await db.migration_status(pool))
            rolled = await db.rollback_last(pool)
            assert rolled == "052_platform_customer_test_mode.sql"
            assert await pool.fetchval("SELECT to_regclass('platform_customer_test_sessions')") is None
            # Re-applying restores the rolled-back migration.
            assert await db.migrate(pool) == [rolled]
            assert await pool.fetchval("SELECT to_regclass('platform_customer_test_sessions')") is not None
        finally:
            await pool.close()

    asyncio.run(run())
