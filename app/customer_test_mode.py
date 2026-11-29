"""Explicit, isolated customer-like escalation testing for platform admins."""
from __future__ import annotations

import re
import uuid

from . import guard, platform
from .channels import outbound
from .channels.whatsapp import Message

SESSION_MINUTES = 30
_COMMAND = re.compile(r"^/customer(?:@\w+)?(?:\s+(.*))?$", re.I | re.S)
_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$", re.I)


def _command(text: str | None) -> list[str] | None:
    match = _COMMAND.fullmatch((text or "").strip())
    if not match:
        return None
    return (match.group(1) or "").strip().split(maxsplit=2)


async def handle_admin_command(ctx, msg: Message) -> bool:
    """Handle /customer controls before the platform assistant or owner router."""
    if not msg.sender.startswith("tg:") or not platform.is_platform(ctx.settings, msg.sender):
        return False
    parts = _command(msg.text)
    if parts is None:
        return False
    operation = (parts[0].lower() if parts else "help")
    if operation in ("help", ""):
        body = (
            "Customer test mode (platform admins only)\n"
            "/customer start [shop-slug] [scenario]\n"
            "/customer status\n/customer stop\n\n"
            "Messages use an isolated synthetic [TEST] customer. Escalation and walk-in questions use the normal handoff rules; booking and payment actions are blocked."
        )
        await outbound.send_plain(ctx, msg.sender, body)
        return True
    if operation == "status":
        row = await ctx.pool.fetchrow(
            "SELECT t.customer_label,t.scenario,t.expires_at,s.name AS salon_name "
            "FROM platform_customer_test_sessions t JOIN salons s ON s.id=t.salon_id "
            "WHERE t.controller_sender=$1 AND t.stopped_at IS NULL AND t.expires_at>now() AND s.active",
            msg.sender,
        )
        if row is None:
            await outbound.send_plain(ctx, msg.sender, "No active customer test session. Use /customer start [shop-slug].")
        else:
            await outbound.send_plain(ctx, msg.sender,
                f"Customer test mode is active for {row['salon_name']} ({row['scenario']}).\n"
                f"Synthetic customer: {row['customer_label']}\nExpires: {row['expires_at'].isoformat()}\n"
                "Use /customer stop to end it.")
        return True
    if operation == "stop":
        changed = await ctx.pool.execute(
            "UPDATE platform_customer_test_sessions SET stopped_at=now() "
            "WHERE controller_sender=$1 AND stopped_at IS NULL", msg.sender)
        active = not str(changed).endswith(" 0")
        await outbound.send_plain(ctx, msg.sender,
            "Customer test mode stopped. Existing synthetic cases remain in Glance for review."
            if active else "No active customer test session.")
        return True
    if operation != "start" or len(parts) > 3:
        await outbound.send_plain(ctx, msg.sender, "Use /customer start [shop-slug] [scenario], /customer status, or /customer stop.")
        return True

    selector = parts[1] if len(parts) > 1 else None
    if selector and not _SLUG.fullmatch(selector):
        await outbound.send_plain(ctx, msg.sender, "Use the exact shop slug shown by /customer start.")
        return True
    scenario = guard.clean_name(parts[2] if len(parts) > 2 else None) or "Escalation test"
    scenario = scenario[:28].strip() or "Escalation test"
    rows = await ctx.pool.fetch(
        "SELECT id::text,name,slug,owner_wa_id,wa_phone_number_id,tg_bot_id "
        "FROM salons WHERE active AND owner_wa_id=$1 AND tg_bot_id=$2 "
        "AND ($3::text IS NULL OR lower(slug)=lower($3)) ORDER BY created_at,id",
        msg.sender, msg.phone_number_id, selector,
    )
    if not rows:
        await outbound.send_plain(ctx, msg.sender,
            "No active Telegram shop owned by this admin matches. The test mode only works for your own shop on this bot.")
        return True
    if len(rows) > 1:
        shops = "\n".join(f"- {row['slug'] or row['name']}" for row in rows[:10])
        await outbound.send_plain(ctx, msg.sender, "Choose your shop explicitly:\n" + shops + "\n\n/customer start <shop-slug>")
        return True

    salon = rows[0]
    label = guard.clean_name(f"[TEST] {scenario}") or "[TEST] Customer"
    label = label[:40]
    customer_wa_id = f"tg:test:{uuid.uuid4()}"
    async with ctx.pool.acquire() as con:
        async with con.transaction():
            await con.execute(
                "UPDATE platform_customer_test_sessions SET stopped_at=now() "
                "WHERE controller_sender=$1 AND stopped_at IS NULL", msg.sender)
            await con.execute(
                "INSERT INTO platform_customer_test_sessions "
                "(controller_sender,salon_id,phone_number_id,customer_wa_id,customer_label,scenario,expires_at) "
                "VALUES ($1,$2::uuid,$3,$4,$5,$6,now()+($7 * interval '1 minute'))",
                msg.sender, salon["id"], msg.phone_number_id, customer_wa_id, label, scenario, SESSION_MINUTES,
            )
    await outbound.send_plain(ctx, msg.sender,
        f"TEST CUSTOMER MODE ON — {salon['name']}\n"
        f"Synthetic customer: {label}\n"
        "Send an escalation message, for example: “I need to speak with the owner about walk-ins.”\n"
        "Escalation and walk-in questions use the normal handoff rules; booking and payment actions are blocked. "
        "Any approved test reply goes only to this admin chat.\n"
        f"Expires in {SESSION_MINUTES} minutes. Use /customer stop to end.")
    return True


async def active_test_session(ctx, msg: Message) -> dict | None:
    """Resolve the current admin test session and revalidate salon ownership/bot."""
    if not msg.sender.startswith("tg:") or not platform.is_platform(ctx.settings, msg.sender):
        return None
    if msg.kind == "text":
        if _command(msg.text) is not None:
            return None
        # Keep explicit owner routes and non-customer slash commands on their existing path.
        if (msg.text or "").lstrip().startswith("/") or platform.owner_request(msg.text or "") is not None:
            return None
    return await ctx.pool.fetchrow(
        "SELECT t.id::text,t.customer_wa_id,t.customer_label,t.scenario,t.salon_id::text "
        "FROM platform_customer_test_sessions t JOIN salons s ON s.id=t.salon_id "
        "WHERE t.controller_sender=$1 AND t.phone_number_id=$2 AND t.stopped_at IS NULL "
        "AND t.expires_at>now() AND s.active AND s.owner_wa_id=$1 AND s.tg_bot_id=$2 "
        "ORDER BY t.created_at DESC LIMIT 1",
        msg.sender, msg.phone_number_id,
    )


def as_test_customer(msg: Message, session: dict) -> Message:
    return Message(
        id=msg.id, sender=session["customer_wa_id"], name=session["customer_label"],
        phone_number_id=msg.phone_number_id, kind=msg.kind, text=msg.text,
        reply_id=msg.reply_id, media_id=msg.media_id, sent_at=msg.sent_at,
        test_salon_id=session["salon_id"], test_controller_sender=msg.sender,
    )


async def escalation_only_response(ctx, msg: Message, salon: dict, chat) -> bool:
    """Process only escalation/walk-in paths; never run booking/payment flows."""
    if msg.kind != "text" or not (msg.text or "").strip():
        await chat.text("Test mode accepts text escalation examples only; audio, images, bookings and payments are disabled.")
        return True
    from . import conversation
    client, state = await conversation._load(ctx, salon["id"], msg.sender, msg.name)
    if await conversation._handoff_before_onboarding(ctx, salon, msg.sender, chat, msg):
        return True
    if guard.classify(msg.text or ""):
        await conversation._handle_sensitive_text(ctx, salon, msg, chat, msg.text or "", client, state)
        return True
    from . import walk_ins
    if walk_ins.classify_question(msg.text or ""):
        await conversation._handle_walk_in_question(ctx, salon, msg, chat, msg.text or "", client, state)
        return True
    else:
        await chat.text(
            "No test case created. Send a message that should require owner review, such as “I need to speak with the owner”. "
            "Booking and payment requests are disabled in test mode.")
        return True
