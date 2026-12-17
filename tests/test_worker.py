"""Background-loop supervision in app.worker: start counts and clean shutdown
without a database, by replacing each loop with a never-finishing stub."""
import asyncio
from types import SimpleNamespace

from app import worker
from app.config import Settings


def _stub_loops(monkeypatch):
    async def forever(ctx):
        await asyncio.Event().wait()

    for name in ("run_sweeper", "webhook_worker", "handoff_outbox_worker", "reminder_loop", "retention_loop"):
        monkeypatch.setattr(worker, name, forever)


def test_start_background_loops_starts_every_loop_and_stop_cancels_all(monkeypatch):
    _stub_loops(monkeypatch)

    async def run():
        ctx = SimpleNamespace(settings=SimpleNamespace(webhook_workers=3))
        tasks = worker.start_background_loops(ctx)
        # 1 sweeper + 3 webhook workers + retention + reminders + handoff outbox.
        assert len(tasks) == 7
        assert all(not t.done() for t in tasks)
        await worker.stop_background_loops(tasks)
        assert all(t.done() for t in tasks)
        assert all(t.cancelled() for t in tasks)

    asyncio.run(run())


def test_webhook_worker_count_is_at_least_one(monkeypatch):
    _stub_loops(monkeypatch)

    async def run():
        ctx = SimpleNamespace(settings=SimpleNamespace(webhook_workers=0))
        tasks = worker.start_background_loops(ctx)
        assert len(tasks) == 5  # count clamped to one webhook worker
        await worker.stop_background_loops(tasks)

    asyncio.run(run())


def test_stop_background_loops_tolerates_none_and_empty():
    asyncio.run(worker.stop_background_loops([]))
    asyncio.run(worker.stop_background_loops([None]))


def test_background_loops_enabled_defaults_on_and_can_be_disabled():
    s = Settings(_env_file=None, database_url="postgresql://example.invalid/db")
    assert s.background_loops_enabled is True
    s = Settings(_env_file=None, database_url="postgresql://example.invalid/db", background_loops_enabled=False)
    assert s.background_loops_enabled is False
