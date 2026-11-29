"""The platform admin can act as a synthetic escalation customer in their own shop."""
import os

import pytest

from app import binding, handoff_outbox
from app.channels.whatsapp import Message
from app.inbound import inbound

DSN = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not DSN, reason="needs TEST_DATABASE_URL")
ADMIN = "tg:9001"


def test_customer_command_parser_is_explicit_and_does_not_match_normal_chat():
    from app.customer_test_mode import _command

    assert _command("/customer start zuri-cuts Walk-in question") == ["start", "zuri-cuts", "Walk-in question"]
    assert _command("/customer@rembo_test_bot stop") == ["stop"]
    assert _command("please test a customer") is None


@needs_db
@pytest.mark.asyncio
async def test_admin_test_customer_creates_real_escalation_and_approved_reply_returns_only_to_admin():
    from tests.harness import app, build

    pool, out, salon_id = await build(DSN, platform_owner_id=ADMIN)
    await pool.execute("UPDATE salons SET owner_wa_id=$2 WHERE id=$1::uuid", salon_id, ADMIN)
    slug = await binding.ensure_slug(pool, salon_id, "Zuri Cuts")
    ctx = app.state.ctx

    await inbound(ctx, Message("tg:501", ADMIN, "Admin", "tg:111", "text",
                               f"/customer start {slug} Walk-in question"))
    session = await pool.fetchrow(
        "SELECT customer_wa_id,customer_label,scenario FROM platform_customer_test_sessions "
        "WHERE controller_sender=$1 AND stopped_at IS NULL", ADMIN)
    assert session is not None
    assert session["customer_wa_id"].startswith("tg:test:")
    assert session["customer_label"].startswith("[TEST]")
    assert session["scenario"] == "Walk-in question"

    # The synthetic customer path uses the actual escalation guard and handoff service.
    await inbound(ctx, Message("tg:502", ADMIN, "Admin", "tg:111", "text",
                               "Are walk-ins accepted this afternoon?"))
    case = await pool.fetchrow(
        "SELECT h.id::text,h.version,h.category,c.wa_id,c.name FROM handoffs h "
        "JOIN clients c ON c.id=h.client_id WHERE h.salon_id=$1::uuid AND h.status='open'",
        salon_id)
    assert case is not None
    assert case["category"] == "walk_in_availability"
    assert case["wa_id"] == session["customer_wa_id"]
    assert case["name"].startswith("[TEST]")

    # Ordinary business actions are blocked and do not create booking records.
    await inbound(ctx, Message("tg:503", ADMIN, "Admin", "tg:111", "text", "Book me for a fade tomorrow"))
    assert await pool.fetchval("SELECT count(*) FROM bookings") == 0
    assert await pool.fetchval("SELECT count(*) FROM handoffs WHERE salon_id=$1::uuid", salon_id) == 1
    case_version = await pool.fetchval("SELECT version FROM handoffs WHERE id=$1::uuid", case["id"])

    # Glance approval resolves the synthetic recipient through the durable test mapping.
    await pool.execute("UPDATE salons SET owner_wa_id='tg:9002' WHERE id=$1::uuid", salon_id)
    with pytest.raises(PermissionError, match="different owner"):
        await handoff_outbox.approve_reply(
            pool, salon_id, case["id"], "tg:9002", int(case_version),
            "This must not go to the previous admin.", "test-admin-approval-1")
    await pool.execute("UPDATE salons SET owner_wa_id=$2 WHERE id=$1::uuid", salon_id, ADMIN)
    approved = await handoff_outbox.approve_reply(
        pool, salon_id, case["id"], ADMIN, int(case_version),
        "Thanks for checking. The owner will confirm shortly.", "test-admin-approval-1")
    recipient = await pool.fetchval("SELECT recipient FROM outbound_outbox WHERE id=$1::uuid", approved["id"])
    assert recipient == ADMIN
    assert await handoff_outbox.dispatch_one(ctx) == "submitted"
    assert out.tg_bodies("9001")[-1] == "Thanks for checking. The owner will confirm shortly."
    assert not any(str(message.get("chat_id", "")).startswith("test:") for message in out.tg if message["method"] == "sendMessage")

    await pool.close()


@needs_db
@pytest.mark.asyncio
async def test_customer_test_mode_requires_admin_owned_shop_and_stop_disables_routing():
    from tests.harness import app, build

    pool, _out, salon_id = await build(DSN, platform_owner_id=ADMIN)
    await pool.execute("UPDATE salons SET owner_wa_id='tg:someone-else' WHERE id=$1::uuid", salon_id)
    ctx = app.state.ctx

    await inbound(ctx, Message("tg:601", ADMIN, "Admin", "tg:111", "text", "/customer start zuri-cuts"))
    assert await pool.fetchval("SELECT count(*) FROM platform_customer_test_sessions WHERE controller_sender=$1", ADMIN) == 0

    await pool.execute("UPDATE salons SET owner_wa_id=$2 WHERE id=$1::uuid", salon_id, ADMIN)
    slug = await binding.ensure_slug(pool, salon_id, "Zuri Cuts")
    await inbound(ctx, Message("tg:602", ADMIN, "Admin", "tg:111", "text", f"/customer start {slug}"))
    await pool.execute("UPDATE salons SET owner_wa_id='tg:someone-else' WHERE id=$1::uuid", salon_id)
    await inbound(ctx, Message("tg:603", ADMIN, "Admin", "tg:111", "text", "I need to speak with the owner."))
    assert await pool.fetchval("SELECT count(*) FROM handoffs WHERE salon_id=$1::uuid", salon_id) == 0
    await inbound(ctx, Message("tg:604", ADMIN, "Admin", "tg:111", "text", "/customer stop"))
    assert await pool.fetchval(
        "SELECT count(*) FROM platform_customer_test_sessions WHERE controller_sender=$1 AND stopped_at IS NULL", ADMIN) == 0
    await inbound(ctx, Message("tg:605", ADMIN, "Admin", "tg:111", "text", "I need to speak with the owner."))
    assert await pool.fetchval("SELECT count(*) FROM handoffs WHERE salon_id=$1::uuid", salon_id) == 0
    await pool.close()
