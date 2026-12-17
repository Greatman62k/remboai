"""Background loops and runtime construction, shared by the web process and
the standalone worker.

The web app (app.main lifespan) and `python -m app.worker` build the same
runtime and run the same loops: the payment sweeper, webhook workers,
reminder and retention loops, and the handoff outbox worker. The default
deployment keeps them in the web process (`background_loops_enabled`);
set it to false on the web process and run this module as its own process
to scale background work independently.
"""
from __future__ import annotations

import asyncio
import dataclasses
import logging
import signal
from typing import Any

import httpx

from . import logs
from .agent import AgentModel
from .ai.budget import Budget
from .ai.llm import Extractor
from .ai.vision import StyleMatcher
from .ai.voice import Transcriber
from .channels.outbound import rekey_legacy_trace_threads
from .channels.telegram import Channels, Telegram, run_poller
from .channels.whatsapp import WhatsApp
from .config import get_settings
from .ctx import Ctx
from .db import make_pool, migrate
from .hardening import startup_checks
from .handoff_outbox import worker as handoff_outbox_worker
from .inbound import inbound
from .mpesa import Daraja
from .payments import run_sweeper
from .token_crypto import verify_stored_tokens
from .webhook_jobs import purge_expired_data, webhook_worker

log = logging.getLogger("rembo.worker")


def _redis_label(url: str) -> str:
    """The Redis host for startup logs. The URL carries the password, which must never reach a log line."""
    from urllib.parse import urlsplit
    try:
        host = urlsplit(url or "").hostname
    except ValueError:
        host = None
    return host or "redis"


@dataclasses.dataclass
class Runtime:
    ctx: Any
    pool: Any
    http: Any
    redis_client: Any
    wa: Any
    tg: Any


async def build_runtime(s) -> Runtime:
    """Create the pool, HTTP client, Redis client and request context.

    Migrations, legacy trace rekeying and stored-token verification run here
    so both entry points get identical startup semantics."""
    pool = await make_pool(s.database_url, max_size=s.db_pool_max)
    for name in await migrate(pool):
        log.info("applied migration %s", name)
    rekeyed_threads = await rekey_legacy_trace_threads(pool, s)
    if rekeyed_threads:
        log.info("rekeyed %d legacy conversation trace threads", rekeyed_threads)
    await verify_stored_tokens(pool, s)
    http = httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=10.0))
    wa = WhatsApp(http, s.graph_version)
    redis_client = None
    try:
        from redis.asyncio import from_url as redis_from_url
        redis_client = redis_from_url(s.redis_url, decode_responses=False, socket_connect_timeout=2, socket_timeout=2)
        await redis_client.ping()
        log.info("redis connected %s", _redis_label(s.redis_url))
    except Exception as e:
        log.warning("redis unavailable (%s): using local fallback", e.__class__.__name__)
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:
                pass
            redis_client = None
    budget = Budget(pool, s)
    llm = Extractor(http, s, budget, pool, redis_client)
    voice = Transcriber(http, s, budget, redis_client)
    tg = Telegram(http, s.telegram_bot_token) if s.telegram_bot_token else None
    agent_model = AgentModel(http, s, budget, llm.endpoints, pool) if getattr(s, "agent_mode", "off") == "on" else None
    ctx = Ctx(s, pool, Channels(wa, tg), llm, redis_client, Daraja(http, s), voice, StyleMatcher(http, s, llm.endpoints, budget), agent_model)
    if agent_model is not None:
        log.info("agent mode ON: the model drives the receptionist through tools (protocol %s)", s.agent_protocol)
    return Runtime(ctx=ctx, pool=pool, http=http, redis_client=redis_client, wa=wa, tg=tg)


async def close_runtime(runtime: Runtime) -> None:
    await runtime.http.aclose()
    if runtime.redis_client is not None:
        try:
            await runtime.redis_client.aclose()
        except Exception:
            pass
    await runtime.pool.close()


async def start_telegram(ctx, tg):
    """Set the Telegram webhook or start polling, per configuration.

    Returns the poller task in poll mode, otherwise None."""
    if not tg:
        return None
    s = ctx.settings
    mode = s.telegram_mode if s.telegram_mode != "auto" else ("webhook" if s.public_base_url.startswith("https://") else "poll")
    if mode == "webhook":
        if not s.telegram_webhook_secret or not await tg.set_webhook(f"{s.public_base_url.rstrip('/')}/telegram/webhook", s.telegram_webhook_secret):
            log.error("Telegram webhook was not set")
        return None
    if mode == "poll":
        return asyncio.create_task(run_poller(ctx, tg, inbound))
    return None


async def reminder_loop(ctx):
    while True:
        try:
            await asyncio.sleep(60)
            if getattr(ctx.settings, 'reminder_enabled', True):
                from .reminders import run_reminders
                await run_reminders(ctx)
                try:
                    from .waitlist import sweep_expired
                    await sweep_expired(ctx)
                except Exception:
                    log.exception('waitlist sweep failed')
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception('reminder loop failed')


async def retention_loop(ctx):
    while True:
        try:
            await asyncio.sleep(24 * 3600)
            await purge_expired_data(
                ctx.pool,
                webhook_days=ctx.settings.webhook_retention_days,
                inbound_days=ctx.settings.inbound_retention_days,
                agent_days=ctx.settings.agent_retention_days,
                handoff_days=ctx.settings.handoff_retention_days,
                callback_days=ctx.settings.mpesa_callback_retention_days,
                unmatched_raw_days=ctx.settings.unmatched_raw_retention_days,
            )
            try:
                from .lifecycle import sweep
                await sweep(ctx)
            except Exception:
                log.exception("lifecycle sweep failed")
            try:
                from .reminders import run_reminders
                await run_reminders(ctx)
            except Exception:
                log.exception("reminders failed in retention loop")
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("retention purge failed")


def start_background_loops(ctx) -> list:
    """Start every background loop against ctx. Returns the task list."""
    tasks = [asyncio.create_task(run_sweeper(ctx))]
    for _ in range(max(1, int(getattr(ctx.settings, "webhook_workers", 2)))):
        tasks.append(asyncio.create_task(webhook_worker(ctx)))
    tasks.append(asyncio.create_task(retention_loop(ctx)))
    tasks.append(asyncio.create_task(reminder_loop(ctx)))
    tasks.append(asyncio.create_task(handoff_outbox_worker(ctx)))
    return tasks


async def stop_background_loops(tasks) -> None:
    """Cancel background tasks and wait for them to unwind."""
    live = [t for t in tasks if t is not None]
    for t in live:
        t.cancel()
    if live:
        await asyncio.gather(*live, return_exceptions=True)


async def run_worker() -> None:
    """Standalone worker entry point: build the runtime, run the loops and
    the Telegram poller (in poll mode), and shut down cleanly on SIGINT or
    SIGTERM. Use with background_loops_enabled=false on the web process."""
    s = get_settings()
    try:
        logs.setup(getattr(s, "log_level", "INFO"), getattr(s, "log_format", "text"), getattr(s, "log_file", ""))
    except Exception:
        pass
    startup_checks(s)
    runtime = await build_runtime(s)
    ctx = runtime.ctx
    if not ctx.daraja.configured:
        log.warning("M-Pesa is not fully configured")
    poller = await start_telegram(ctx, runtime.tg)
    tasks = start_background_loops(ctx)
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except (NotImplementedError, RuntimeError):
            pass
    try:
        await stop.wait()
    except asyncio.CancelledError:
        raise
    finally:
        await stop_background_loops(tasks)
        await stop_background_loops([poller] if poller else [])
        await close_runtime(runtime)


if __name__ == "__main__":
    asyncio.run(run_worker())
