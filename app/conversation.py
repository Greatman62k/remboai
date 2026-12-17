"""The conversation router: understand (model, or plain rules if no model answers), then dispatch.

One customer at a time (a database lock per sender); what we remember about them lives in Postgres.
Booking work itself lives in booking_flow.py; this file keeps routing, language and dispatch."""
from __future__ import annotations

import dataclasses
import json
import logging
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from .names import LABEL, S_LABEL
from . import agent, binding, guard, handoffs, locks, mpesa, onboarding_chat, owner, payments, platform, screen, smalltalk, waitlist, walk_ins
from .availability import DAY_KEYS
from .booking_flow import (
    book,
    catalog,
    handle_late_tap,
    pay,
    reply,
    save_conversation_state,
    handle_till_claim,
    handle_visit_tap,
    cancel_owner_availability_request,
    expire_owner_availability_checks,
    example_for,
    cancel_or_ask,
    handle_cancel_tap,
    handle_manual_payment_tap,
    match_service,
    menu,
    owner_availability_response,
    resume_late_owner_booking,
    save_stranger,
    stranger_state,
    when_label,
)
from .channels import outbound
from .contact import display_contact
from .ai.llm import Extraction, Result, rule_extract
from .reminders import handle_still_tap
from .messages import t
from .channels.whatsapp import Message, mask

log = logging.getLogger("rembo.conv")
PAY_WORDS = re.compile(r"^\s*(pay|paid|lipa|nimelipa|nimeshalipa|nimetuma|nimeshatuma|done|sent|tuma|retry|resend|tena|try again)(\s+(now|sasa|hivi|tayari))?\W*$", re.I)
WAITLIST_WORDS = re.compile(r"^\s*(waitlist|waiting list|notify me|let me know|nijulishe|niweke|weka jina)\W*$", re.I)
DIRECT_CUSTOMER_BOOKING = re.compile(
    r"\b(?:i\s+(?:want|need|would like|'d like)\s+to\s+book|book\s+me(?:\s+for)?|can\s+i\s+book|"
    r"naomba\s+kuweka\s+miadi|nataka\s+kuweka\s+miadi)\b", re.I)
PLATFORM_OWNER_ACTION_TAP = re.compile(r"^(availability|till):(yes|no):([0-9a-fA-F-]{36})$")


def _explicit_customer_booking(text: str, services: list[dict]) -> bool:
    if onboarding_chat.wants_customer_booking(text) or DIRECT_CUSTOMER_BOOKING.search(text or ""):
        return True
    for service in services:
        for name in (service.get("name"), *service.get("aliases", [])):
            if not name:
                continue
            term = re.escape(str(name).strip())
            if re.search(rf"\b(?:nataka|naomba)\s+(?:a\s+)?{term}\b", text or "", re.I):
                return True
            if re.search(rf"\b(?:book|schedule)\s+(?:me\s+)?(?:a\s+)?{term}\b", text or "", re.I):
                return True
    return False


class Chat:
    """Sends to one customer on one salon's number."""

    def __init__(self, ctx, salon, to: str):
        self.ctx, self.salon, self.pid, self.to = ctx, salon, salon["wa_phone_number_id"], to

    async def text(self, body: str) -> bool:
        return await outbound.send_text(self.ctx, self.salon, self.to, body)

    async def buttons(self, body: str, buttons: list[tuple[str, str]]) -> bool:
        return await outbound.send_buttons(self.ctx, self.salon, self.to, body, buttons)


def _tap_is_duplicate(st: dict, reply_id: str | None, now: datetime) -> bool:
    last = st.get("last_tap")
    if not last or not reply_id:
        return False
    try:
        at = datetime.fromisoformat(last.get("at")) if isinstance(last.get("at"), str) else last.get("at")
        if at and (now - at).total_seconds() < 60 and last.get("id") == reply_id:
            return True
    except Exception:
        return False
    return False


async def handle(ctx, msg: Message) -> None:
    """Serialise one sender's messages, so rapid taps cannot interleave. The lock is a lease row, not a connection: nothing is pinned
    in the pool while the model thinks and the replies go out."""
    with outbound.customer_test_delivery_lifecycle():
        async with locks.hold(ctx.pool, f"conv:{msg.phone_number_id}:{msg.sender}"):
            if msg.test_salon_id and msg.test_controller_sender:
                outbound.activate_customer_test_delivery(msg.sender, msg.test_controller_sender)
            await _handle(ctx, msg)


async def _load(ctx, salon_id: str, wa_id: str, name: str | None) -> tuple[dict, dict]:
    client = await ctx.pool.fetchrow(
        "INSERT INTO clients (salon_id, wa_id, name) VALUES ($1::uuid,$2,$3) "
        "ON CONFLICT (salon_id, wa_id) DO UPDATE SET name = COALESCE(EXCLUDED.name, clients.name) "
        "RETURNING id::text, wa_id, lang, name", salon_id, wa_id, name)
    raw = await ctx.pool.fetchval("SELECT state FROM conversations WHERE salon_id=$1::uuid AND wa_id=$2", salon_id, wa_id)
    state = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    if not isinstance(state.get("history"), list):
        state["history"] = []
    return dict(client), state or {"history": []}


async def _handoff_before_onboarding(ctx, salon: dict, sender: str, chat: Chat, msg: Message) -> bool:
    """Keep every open case paused and append subsequent customer messages to it."""
    row = await ctx.pool.fetchrow(
        "SELECT h.id::text,h.created_at,h.category,c.id::text AS client_id,c.lang FROM handoffs h "
        "JOIN clients c ON c.id=h.client_id AND c.salon_id=h.salon_id "
        "WHERE h.salon_id=$1::uuid AND c.wa_id=$2 AND h.status='open' "
        "ORDER BY h.created_at DESC LIMIT 1", salon["id"], sender,
    )
    if row is not None:
        content = msg.text or ("[Voice message; audio not stored]" if msg.kind == "audio" else "[Message; attachment not stored]")
        await handoffs.record_customer_message(ctx.pool, salon["id"], sender, content, msg.id)
        client_lang = row["lang"] or "en"
        state = await ctx.pool.fetchval(
            "SELECT state FROM conversations WHERE salon_id=$1::uuid AND wa_id=$2", salon["id"], sender)
        state = state if isinstance(state, dict) else json.loads(state or "{}")
        state = state if isinstance(state, dict) else {}
        state.update({"state": "handoff", "category": row["category"]})
        await reply(ctx, salon["id"], sender, state, chat, guard.reply_for("waiting", client_lang))
        return True

    # A resolved case may leave stale conversation state behind; that state does
    # not itself constitute an open handoff and can safely be cleared.
    await ctx.pool.execute(
        "UPDATE conversations SET state=COALESCE(state,'{}'::jsonb)-'state'-'category', updated_at=now() "
        "WHERE salon_id=$1::uuid AND wa_id=$2 AND state->>'state'='handoff'",
        salon["id"], sender,
    )
    return False


async def _handle_sensitive_text(ctx, salon: dict, msg: Message, chat: Chat, text: str,
                                client: dict | None = None, state: dict | None = None) -> bool:
    """Escalate safety-sensitive customer text before a workflow or model can consume it."""
    hit = guard.classify(text)
    if not hit:
        return False
    if client is None:
        client, state = await _load(ctx, salon["id"], msg.sender, msg.name)
    category, detected_lang = hit
    if category == "complaint" and (state or {}).get("state") in ("awaiting_feedback", "awaiting_feedback_detail"):
        # A service complaint in the dedicated feedback exchange belongs to the
        # feedback assistant. Medical, legal, payment, and safety handoffs remain guarded.
        return False
    lang = detected_lang if detected_lang in ("en", "sw") else client["lang"]
    await guard.hand_off(ctx, salon, client, lang, category, text)
    handoff_state = {**(state or {"history": []}), "state": "handoff", "category": category}
    await reply(ctx, salon["id"], msg.sender, handoff_state, chat, guard.reply_for(category, lang))
    return True


def _visit_feedback_expired(state: dict) -> bool:
    raw = state.get("visit_feedback_at")
    if raw is None:
        # Older pending feedback states predate the expiry marker; let one reply
        # finish them instead of silently dropping the customer's message.
        return False
    try:
        stamp = datetime.fromisoformat(raw) if isinstance(raw, str) else raw
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=ZoneInfo("UTC"))
        age = (datetime.now(ZoneInfo("UTC")) - stamp.astimezone(ZoneInfo("UTC"))).total_seconds()
        return age < 0 or age > 24 * 3600
    except (AttributeError, TypeError, ValueError):
        return True


async def _record_visit_feedback(ctx, salon: dict, client: dict, state: dict, chat: Chat, lang: str, text: str) -> None:
    booking_id = state.get("visit_booking")
    row = await ctx.pool.fetchrow(
        "SELECT v.feedback, b.starts_at, sv.name AS service, c.wa_id AS phone, c.name AS client_name, "
        "c.lang, s.owner_wa_id, " + S_LABEL + " AS salon_name FROM visit_checks v "
        "JOIN bookings b ON b.id=v.booking_id JOIN services sv ON sv.id=b.service_id "
        "JOIN clients c ON c.id=b.client_id JOIN salons s ON s.id=b.salon_id "
        "WHERE v.booking_id=$1::uuid AND v.salon_id=$2::uuid AND v.client_id=$3::uuid",
        booking_id, salon["id"], client["id"],
    ) if booking_id else None
    if row is None:
        await save_conversation_state(ctx, salon["id"], chat.to, {"history": state.get("history", [])})
        return

    feedback = guard.clean(text)[:500]
    if not feedback:
        await reply(ctx, salon["id"], chat.to, state, chat, t(lang, "visit_feedback_neutral", salon=salon["name"]))
        return
    previous = (row["feedback"] or "").strip()
    phase = "details" if state.get("state") == "awaiting_feedback_detail" else "feedback"
    combined = "\n".join(part for part in (previous, feedback) if part)[:1000]
    await ctx.pool.execute(
        "UPDATE visit_checks SET feedback=$2, answered_at=now() WHERE booking_id=$1::uuid",
        booking_id, combined,
    )

    owner_notified = False
    if row["owner_wa_id"]:
        tz = ZoneInfo(salon["timezone"])
        owner_body = t(
            "en", "owner_visit_feedback",
            client=row["client_name"] or display_contact(row["phone"]),
            phone=display_contact(row["phone"]), service=row["service"],
            when=when_label(row["starts_at"], tz), feedback=feedback,
        )
        owner_notified = await outbound.send_text(ctx, salon, row["owner_wa_id"], owner_body)
        if not owner_notified:
            log.warning("could not deliver post-visit feedback to the owner for booking %s", booking_id)

    from .agent.visit_feedback import reply as feedback_reply
    sentiment, body = await feedback_reply(
        ctx, salon=row["salon_name"], service=row["service"], lang=row["lang"] or lang,
        phase=phase, feedback=feedback, previous_feedback=previous, owner_notified=owner_notified,
    )
    if phase == "feedback" and sentiment == "negative":
        next_state = {
            "state": "awaiting_feedback_detail", "visit_booking": booking_id,
            "visit_feedback_at": state.get("visit_feedback_at") or datetime.now(ZoneInfo("UTC")).isoformat(),
            "history": state.get("history", []),
        }
    else:
        next_state = {"history": state.get("history", [])}
    await reply(ctx, salon["id"], chat.to, next_state, chat, body)


async def _customer_has_selected_salon(ctx, msg: Message, salon: dict, linked: bool) -> bool:
    """Only attach an early customer handoff to a salon the sender actually selected."""
    if linked:
        return True
    bound_id = await binding.bound_salon(ctx.pool, msg.sender)
    if bound_id:
        return bound_id == salon["id"]
    count = await ctx.pool.fetchval(
        "SELECT count(*) FROM salons WHERE active AND (wa_phone_number_id=$1 OR tg_bot_id=$1)",
        msg.phone_number_id,
    )
    # A dedicated WhatsApp business number identifies its tenant. The shared
    # Telegram bot does not, even while only one business is registered.
    return int(count or 0) == 1 and not msg.sender.startswith("tg:")


async def _owned_channel_salons(ctx, sender: str, phone_number_id: str, selector: str | None = None) -> list[dict]:
    rows = await ctx.pool.fetch(
        "SELECT id::text, name, slug, wa_phone_number_id, wa_access_token, timezone, open_hours, walk_in_policy, deposit_kes, owner_wa_id, tg_bot_id "
        "FROM salons WHERE active AND owner_wa_id=$1 AND (wa_phone_number_id=$2 OR tg_bot_id=$2) "
        "AND ($3::text IS NULL OR lower(slug)=lower($3)) ORDER BY created_at, id",
        sender, phone_number_id, selector,
    )
    return [dict(row) for row in rows]


async def _platform_owner_action_tap(ctx, msg: Message) -> bool:
    """Route a platform owner's business-action button to its owned salon before the platform hub."""
    match = PLATFORM_OWNER_ACTION_TAP.fullmatch(msg.reply_id or "")
    if msg.kind != "interactive" or not match:
        return False
    action, _, object_id = match.groups()
    if action == "availability":
        row = await ctx.pool.fetchrow(
            "SELECT s.id::text, s.name, s.slug, s.wa_phone_number_id, s.wa_access_token, s.timezone, "
            "s.open_hours, s.walk_in_policy, s.deposit_kes, s.owner_wa_id, s.tg_bot_id "
            "FROM bookings b JOIN salons s ON s.id=b.salon_id "
            "WHERE b.id=$1::uuid AND s.owner_wa_id=$2 AND (s.wa_phone_number_id=$3 OR s.tg_bot_id=$3)",
            object_id, msg.sender, msg.phone_number_id,
        )
    else:
        row = await ctx.pool.fetchrow(
            "SELECT s.id::text, s.name, s.slug, s.wa_phone_number_id, s.wa_access_token, s.timezone, "
            "s.open_hours, s.walk_in_policy, s.deposit_kes, s.owner_wa_id, s.tg_bot_id "
            "FROM payments p JOIN bookings b ON b.id=p.booking_id JOIN salons s ON s.id=b.salon_id "
            "WHERE p.id=$1::uuid AND s.owner_wa_id=$2 AND (s.wa_phone_number_id=$3 OR s.tg_bot_id=$3)",
            object_id, msg.sender, msg.phone_number_id,
        )
    if row is None:
        return False
    salon = dict(row)
    await outbound.set_conversation_salon(ctx, salon["id"])
    return await owner.handle_tap(ctx, salon, msg.sender, msg.reply_id)


_REGISTRATION_HYPOTHETICAL = re.compile(
    r"\b(?:if\s+i|what\s+if|what\s+happens|suppose\s+i|will\s+i|would\s+i|can\s+i|could\s+i|should\s+i|"
    r"how\s+(?:do|can|should|would|to)|can\s+you|could\s+you|are\s+you\s+able|"
    r"je|naweza|nitaweza|nitabaki)\b", re.I)
def _registration_start(msg: Message) -> bool:
    if msg.kind != "text":
        return False
    text = msg.text or ""
    explicit = onboarding_chat.registration_start_only(text)
    if explicit:
        return True
    request = onboarding_chat.wants_register(text)
    inquiry = text.strip().endswith("?") or _REGISTRATION_HYPOTHETICAL.search(text)
    return request and not inquiry


async def _platform_registration(ctx, msg: Message, session: dict | None) -> None:
    """Allow the platform identity to register its own salon, with ownership confirmation in the wizard."""
    text = msg.text or ""
    if session is None:
        if _registration_start(msg):
            await onboarding_chat.begin(ctx, msg.sender, msg.phone_number_id, text)
            return
        await outbound.send_plain(ctx, msg.sender, platform.help_text(smalltalk.language(text, "en")))
        return

    lang = session.get("lang") or onboarding_chat.detect_lang(text)
    if msg.kind == "audio":
        if not msg.media_id or ctx.voice is None or not ctx.voice.enabled:
            await outbound.send_plain(ctx, msg.sender, t(lang, "voice_failed"))
            return
        await _voice_typing(ctx, msg.sender)
        heard = await _hear(ctx, msg, lang, outbound.salon_token(ctx, None))
        if heard is None or not guard.clean(heard):
            await outbound.send_plain(ctx, msg.sender, t(lang, "voice_failed"))
            return
        text = guard.clean(heard)
        await outbound.update_inbound_text(ctx, text)
    media = {"kind": "image"} if msg.kind == "image" else None
    await onboarding_chat.advance(ctx, msg.sender, msg.phone_number_id, text, media)


async def _platform_voice_language(ctx, sender: str) -> str:
    """Use the platform owner's recent typed language as an ASR hint when available."""
    row = await ctx.pool.fetchrow(
        "SELECT history FROM platform_agent_sessions WHERE sender=$1 AND updated_at > now() - interval '30 minutes'", sender)
    history = row["history"] if row is not None else []
    if isinstance(history, str):
        try:
            history = json.loads(history)
        except ValueError:
            history = []
    if isinstance(history, list):
        for item in reversed(history):
            if isinstance(item, dict) and item.get("role") == "user":
                lang = smalltalk.language(str(item.get("content") or ""), "")
                if lang:
                    return lang
    return "en"


async def _platform_voice(ctx, msg: Message, lang: str) -> Message | None:
    """Transcribe a platform-admin voice note before routing it to the read-only assistant."""
    if not msg.media_id or ctx.voice is None or not ctx.voice.enabled:
        await outbound.send_plain(ctx, msg.sender, t(lang, "voice_failed"))
        return None
    await _voice_typing(ctx, msg.sender)
    heard = await _hear(ctx, msg, lang, outbound.salon_token(ctx, None))
    text = guard.clean(heard)
    if not text:
        await outbound.send_plain(ctx, msg.sender, t(lang, "voice_failed"))
        return None
    await outbound.update_inbound_text(ctx, text)
    return dataclasses.replace(msg, kind="text", text=text, media_id=None)


async def _replay_aware_state(ctx, salon_id: str, msg: Message, st: dict) -> dict:
    """The first attempt at a message records the conversation as it found it. A retry (the first attempt died part way, having maybe
    saved a later state) starts again from that record, so it takes the same path and its replies, bookings and prompts match the
    first attempt's, which is what lets them be recognised and not repeated."""
    snap = await ctx.pool.fetchval("SELECT state_before FROM inbound_messages WHERE wa_message_id=$1", msg.id)
    if snap is None:
        await ctx.pool.execute("UPDATE inbound_messages SET state_before=$2::jsonb WHERE wa_message_id=$1 AND state_before IS NULL", msg.id, json.dumps(st))
        return st
    restored = snap if isinstance(snap, dict) else json.loads(snap)
    log.info("handling %s again: starting from the conversation as it was before the first attempt", msg.id)
    await save_conversation_state(ctx, salon_id, msg.sender, restored)
    return restored


async def _handle_walk_in_question(ctx, salon: dict, msg: Message, chat: Chat, text: str,
                                   client: dict | None = None, state: dict | None = None,
                                   *, state_replayed: bool = False,
                                   user_message_recorded: bool = False) -> bool:
    intent = walk_ins.classify_question(text)
    if intent is None:
        return False
    if client is None or state is None:
        client, state = await _load(ctx, salon["id"], msg.sender, msg.name)
    if not state_replayed:
        state = await _replay_aware_state(ctx, salon["id"], msg, state)

    # A resolved case may leave the old pause marker behind in conversation state.
    if state.get("state") == "handoff":
        state = {key: value for key, value in state.items() if key not in ("state", "category")}
    lang = smalltalk.language(text, client.get("lang") or "en")
    policy = walk_ins.normalize_policy(salon.get("walk_in_policy"))
    response = walk_ins.customer_reply(policy, lang) if intent == "policy" else None
    if response is not None:
        if not user_message_recorded:
            state.setdefault("history", []).append({
                "role": "user", "text": text,
                "ts": datetime.now(ZoneInfo(salon["timezone"])).isoformat(),
            })
        await reply(ctx, salon["id"], msg.sender, state, chat, response)
        return True

    category = "walk_in_availability" if intent == "availability" else "walk_in_policy"
    await guard.hand_off(ctx, salon, client, lang, category, text)
    handoff_state = {**state, "state": "handoff", "category": category}
    await reply(ctx, salon["id"], msg.sender, handoff_state, chat, guard.reply_for(category, lang))
    return True


async def _salon_row(ctx, salon_id: str) -> dict | None:
    row = await ctx.pool.fetchrow(
        "SELECT id::text, " + LABEL + " AS name, wa_phone_number_id, wa_access_token, timezone, open_hours, walk_in_policy, deposit_kes, owner_wa_id, tg_bot_id FROM salons WHERE id=$1::uuid AND active",
        salon_id)
    if row is None:
        return None
    out = dict(row)
    if isinstance(out["open_hours"], str):
        out["open_hours"] = json.loads(out["open_hours"])
    return out


async def _resolve_salon(ctx, msg: Message, salon: dict) -> tuple[dict, bool]:
    """A /start deep link names and remembers the salon. A live remembered binding may also route
    the sender. The initial salon row is only a routing candidate; shared-bot customers still need
    an explicit link or binding before entering its customer flow."""
    text = (msg.text or "")
    arg = text[len("/start"):].strip() if text.startswith("/start") else ""
    linked = False
    if arg and " " not in arg and arg.lower() not in ("register", "sajili", "anzisha"):
        target_id = await binding.bind_sender(ctx.pool, msg.sender, arg)
        if target_id is not None:
            target = await _salon_row(ctx, target_id)
            if target is not None:
                return target, True
    bound_id = await binding.bound_salon(ctx.pool, msg.sender)
    if bound_id is not None and bound_id != salon["id"]:
        target = await _salon_row(ctx, bound_id)
        if target is not None:
            return target, linked
    return salon, linked


async def _identity(ctx, msg: Message, salon: dict, linked: bool, chat: Chat) -> None:
    """Answer 'who are you' and 'how do I use this' as the bot the sender reached.

    A sender linked to a business meets that business's assistant; anyone else meets
    RemboAI itself, with plain steps for owners and customers. Booking state is never
    touched, so asking mid-booking loses nothing."""
    text = msg.text or ""
    lang = smalltalk.language(text, "en")
    helping = smalltalk.asks_help(text)
    target = salon if linked else None
    if target is None:
        bound_id = await binding.bound_salon(ctx.pool, msg.sender)
        if bound_id is not None:
            target = await _salon_row(ctx, bound_id)
    if target is None:
        n = await ctx.pool.fetchval(
            "SELECT count(*) FROM salons WHERE (wa_phone_number_id=$1 OR tg_bot_id=$1) AND active", msg.phone_number_id)
        if n == 1 and not msg.sender.startswith("tg:"):
            target = salon
    if target is None:
        await chat.text(t(lang, "main_help" if helping else "main_identity"))
        return
    services = await catalog(ctx, target["id"])
    await Chat(ctx, target, msg.sender).text(
        t(lang, "assistant_help" if helping else "assistant_identity",
          salon=target["name"], example=example_for(services, lang)))


async def _neutral_route(ctx, msg: Message, salon: dict, linked: bool, chat: Chat) -> tuple[dict | None, bool]:
    """The shared bot belongs to no business: a customer link or a remembered binding
    routes to exactly one salon, and nothing else ever sees another salon's data.
    A dedicated WhatsApp business number identifies its salon. On shared channels,
    only an invite link or existing binding selects a business. Verified owners still
    route to their own business by account identity."""
    if linked:
        return salon, True
    bound_id = await binding.bound_salon(ctx.pool, msg.sender)
    if bound_id == salon["id"]:
        return salon, False
    count = await ctx.pool.fetchval(
        "SELECT count(*) FROM salons WHERE (wa_phone_number_id=$1 OR tg_bot_id=$1) AND active",
        msg.phone_number_id,
    )
    # A dedicated WhatsApp business number provides the tenant context. A shared
    # Telegram bot does not, even while only one business is registered.
    if int(count or 0) == 1 and not msg.sender.startswith("tg:"):
        return salon, False
    owned = [r for r in await ctx.pool.fetch(
        "SELECT id::text FROM salons WHERE owner_wa_id=$1 AND (wa_phone_number_id=$2 OR tg_bot_id=$2) AND active",
        msg.sender, msg.phone_number_id)]
    if len(owned) == 1:
        target = await _salon_row(ctx, owned[0]["id"])
        return (target or salon), False
    # Never infer a customer's business from a sole-tenant default or a typed
    # business name. The owner must share the invite link; that link carries the
    # business slug and binds this sender before customer tools or records are used.
    await _unallocated(ctx, msg)
    return None, False


async def _unallocated(ctx, msg: Message) -> None:
    """The shared bot with no business selected. It can answer general questions,
    explain setup, tell a sender their own id, and start registration.

    It has no access to salon records. Each exchange is retained in stranger_state."""
    text = msg.text or ""
    if msg.kind == "audio":
        lang = smalltalk.language(text, "en")
        if not msg.media_id or ctx.voice is None or not ctx.voice.enabled:
            await outbound.send_plain(ctx, msg.sender, t(lang, "voice_failed"))
            return
        await _voice_typing(ctx, msg.sender)
        heard = await _hear(ctx, msg, lang, outbound.salon_token(ctx, None))
        text = guard.clean(heard)
        if not text:
            await outbound.send_plain(ctx, msg.sender, t(lang, "voice_failed"))
            return
        await outbound.update_inbound_text(ctx, text)
        msg = dataclasses.replace(msg, kind="text", text=text, media_id=None)
    st = await stranger_state(ctx, msg.sender)
    hist = list(st.get("history") or []) + [{"role": "user", "text": text[:500], "ts": datetime.now(ZoneInfo("UTC")).isoformat()}]

    async def answer(body: str) -> None:
        hist.append({"role": "assistant", "text": body[:500], "ts": datetime.now(ZoneInfo("UTC")).isoformat()})
        await save_stranger(ctx, msg.sender, {**st, "history": hist})
        await outbound.send_plain(ctx, msg.sender, body)

    sess = await onboarding_chat.load_session(ctx.pool, msg.sender)
    if sess is not None:
        if msg.kind == "text":
            await onboarding_chat.advance(ctx, msg.sender, msg.phone_number_id, text, None)
        elif msg.kind == "image" and msg.media_id:
            await onboarding_chat.advance(ctx, msg.sender, msg.phone_number_id, text, {"kind": "image"})
        else:
            lang = sess.get("lang") or smalltalk.language(text, "en")
            await answer(t(lang, "voice_failed" if msg.kind == "audio" else "main_help"))
            return
        await save_stranger(ctx, msg.sender, {**st, "history": hist})
        return
    lowered = text.strip().lower()
    if msg.kind == "text" and lowered in ("/id", "my id", "myid", "id"):
        await answer(t(smalltalk.language(text, "en"), "my_id", id=msg.sender))
        return
    if _registration_start(msg):
        await onboarding_chat.begin(ctx, msg.sender, msg.phone_number_id, text)
        await save_stranger(ctx, msg.sender, {**st, "history": hist})
        return
    lang = smalltalk.language(text, "en")
    if msg.kind == "audio":
        await answer(t(lang, "main_voice"))
        return
    if msg.kind == "image":
        await answer(t(lang, "main_photo"))
        return
    if agent.enabled(ctx):
        from .agent import bare_assistant
        if await bare_assistant.turn(ctx, msg, st, hist):
            return
    if smalltalk.asks_user_identity(text):
        await answer(t(lang, "main_unallocated_identity"))
        return
    if smalltalk.asks_help(text):
        await answer(t(lang, "main_help"))
        return
    if smalltalk.asks_identity(text):
        await answer(t(lang, "main_identity"))
        return
    if smalltalk.thanks(text) is not None:
        await answer(t(lang, "main_thanks"))
        return
    if smalltalk.opener(text) is not None:
        await answer(t(lang, "main_hello"))
        return
    if int(st.get("main_sends") or 0) >= 2:
        await answer(t(lang, "main_nudge"))
        return
    body = t(lang, "main_identity")
    hist.append({"role": "assistant", "text": body[:500], "ts": datetime.now(ZoneInfo("UTC")).isoformat()})
    await save_stranger(ctx, msg.sender, {**st, "history": hist, "main_sends": int(st.get("main_sends") or 0) + 1})
    await outbound.send_plain(ctx, msg.sender, body)


@dataclasses.dataclass
class _SalonRoute:
    handled: bool
    salon: dict | None = None
    msg: Message | None = None
    linked: bool = False
    explicit_owner_route: bool = False
    platform_owner_route: bool = False

async def _glance_pairing_pre_route(ctx, msg) -> bool:
    # Resolve Glance pairing against the incoming Telegram owner/bot context
    # before ordinary salon routing can fall back to the bot's default salon.
    if msg.kind == "text" and msg.sender.startswith("tg:"):
        pairing_text = msg.text or ""
        pairing_selector = None
        owner_request = platform.owner_request(pairing_text)
        if owner_request is not None:
            pairing_selector, routed_text = owner_request
            pairing_text = routed_text
        if pairing_text and await owner.handle_glance_pairing_reply(
                ctx, msg.sender, msg.phone_number_id, pairing_text,
                salon_selector=pairing_selector):
            return True
        if pairing_text and owner.is_glance_pairing_request(pairing_text):
            if await owner.handle_glance_pairing_request(
                    ctx, msg.sender, msg.phone_number_id, pairing_text,
                    salon_selector=pairing_selector):
                return True

    return False

async def _apply_customer_test_mode(ctx, msg, platform_sender):
    # An explicit admin-only test session turns subsequent ordinary text into a
    # synthetic customer identity. Control commands and owner/pairing routes stay
    # on the normal platform path.
    test_customer = False
    if platform_sender:
        from . import customer_test_mode
        if await customer_test_mode.handle_admin_command(ctx, msg):
            return msg, platform_sender, test_customer, True
        session = await customer_test_mode.active_test_session(ctx, msg)
        if session is not None:
            msg = customer_test_mode.as_test_customer(msg, session)
            outbound.activate_customer_test_delivery(msg.sender, msg.test_controller_sender)
            test_customer = True
            platform_sender = False

    return msg, platform_sender, test_customer, False

async def _resolve_salon_route(ctx, msg, platform_sender):
    explicit_owner_route = False
    platform_owner_route = False
    if platform_sender:
        if await _platform_owner_action_tap(ctx, msg):
            return _SalonRoute(handled=True)
        platform_audio = msg.kind == "audio"
        if platform_audio:
            session = await onboarding_chat.load_session(ctx.pool, msg.sender)
            if session is not None:
                await _platform_registration(ctx, msg, session)
                return _SalonRoute(handled=True)
            lang = await _platform_voice_language(ctx, msg.sender)
            transcribed = await _platform_voice(ctx, msg, lang)
            if transcribed is None:
                return _SalonRoute(handled=True)
            msg = transcribed
            if _registration_start(msg):
                await _platform_registration(ctx, msg, None)
                return _SalonRoute(handled=True)
        if msg.kind == "text" and guard.injection(msg.text or ""):
            await guard.strike(ctx.pool, msg.sender, "platform_agent_injection")
            await outbound.send_plain(ctx, msg.sender, platform.help_text(smalltalk.language(msg.text or "", "en")))
            return _SalonRoute(handled=True)
        if (msg.kind == "text" and not platform_audio and platform.is_mutation_command(msg.text or "")
                and await platform.handle(ctx, msg.sender, msg.text or "")):
            return _SalonRoute(handled=True)
        owner_request = platform.owner_request(msg.text or "") if msg.kind == "text" and not platform_audio else None
        if owner_request is None:
            session = await onboarding_chat.load_session(ctx.pool, msg.sender)
            if session is not None or _registration_start(msg):
                await _platform_registration(ctx, msg, session)
                return _SalonRoute(handled=True)
            if msg.kind == "text" and agent.enabled(ctx):
                from .agent import platform_assistant
                if await platform_assistant.turn(ctx, msg):
                    return _SalonRoute(handled=True)
            if (msg.kind == "text" and not (platform_audio and platform.is_mutation_command(msg.text or ""))
                    and await platform.handle(ctx, msg.sender, msg.text or "")):
                return _SalonRoute(handled=True)
            await outbound.send_plain(ctx, msg.sender, platform.help_text(smalltalk.language(msg.text or "", "en")))
            return _SalonRoute(handled=True)
        selector, owner_text = owner_request
        if not owner_text:
            if msg.kind == "text" and agent.enabled(ctx):
                from .agent import platform_assistant
                if await platform_assistant.turn(ctx, msg):
                    return _SalonRoute(handled=True)
            await outbound.send_plain(ctx, msg.sender, platform.help_text(smalltalk.language(msg.text or "", "en")))
            return _SalonRoute(handled=True)
        owned = await _owned_channel_salons(ctx, msg.sender, msg.phone_number_id, selector)
        if len(owned) != 1:
            message = ("No business owned by this account matches that route." if not owned else
                       "Several businesses match. Use /owner <business-slug> | <command>.")
            lang = smalltalk.language(msg.text or "", "en")
            message = ("Hakuna biashara inayolingana na njia hiyo." if lang == "sw" and not owned else
                       "Biashara kadhaa zinafanana. Tumia /owner <slug-ya-biashara> | <amri>." if lang == "sw" else message)
            await outbound.send_plain(ctx, msg.sender, message + "\n\n" + platform.help_text(lang))
            return _SalonRoute(handled=True)
        salon, linked = owned[0], False
        msg = dataclasses.replace(msg, text=owner_text)
        explicit_owner_route = platform_owner_route = True
    elif msg.test_salon_id:
        salon = await _salon_row(ctx, msg.test_salon_id)
        if (salon is None or salon.get("tg_bot_id") != msg.phone_number_id or
                salon.get("owner_wa_id") != msg.test_controller_sender):
            log.warning("rejected stale customer test session for salon %s", msg.test_salon_id)
            return _SalonRoute(handled=True)
        linked = True
    else:
        owner_request = platform.owner_request(msg.text or "") if msg.kind == "text" else None
        if owner_request is not None:
            selector, owner_text = owner_request
            route_lang = smalltalk.language(msg.text or "", "en")
            if not owner_text:
                await outbound.send_plain(ctx, msg.sender, t(route_lang, "owner_route_denied"))
                return _SalonRoute(handled=True)
            owned = await _owned_channel_salons(ctx, msg.sender, msg.phone_number_id, selector)
            if len(owned) != 1:
                key = "owner_route_denied" if not owned else "owner_route_choose"
                await outbound.send_plain(ctx, msg.sender, t(route_lang, key))
                return _SalonRoute(handled=True)
            salon, linked = owned[0], False
            msg = dataclasses.replace(msg, text=owner_text)
            explicit_owner_route = True
        else:
            salon = await ctx.pool.fetchrow(
                "SELECT id::text, name, wa_phone_number_id, wa_access_token, timezone, open_hours, walk_in_policy, deposit_kes, owner_wa_id, tg_bot_id "
                "FROM salons WHERE (wa_phone_number_id=$1 OR tg_bot_id=$1) AND active ORDER BY created_at, id LIMIT 1",
                msg.phone_number_id)
            if salon is None:
                if msg.sender.startswith("tg:"):
                    await _unallocated(ctx, msg)
                else:
                    log.warning("message for a number or bot we do not serve: %s", msg.phone_number_id)
                return _SalonRoute(handled=True)
            salon = dict(salon)
            salon, linked = await _resolve_salon(ctx, msg, salon)
            if not linked:
                owned = await _owned_channel_salons(ctx, msg.sender, msg.phone_number_id)
                if len(owned) == 1:
                    salon = owned[0]

    return _SalonRoute(handled=False, salon=salon, msg=msg, linked=linked,
                       explicit_owner_route=explicit_owner_route,
                       platform_owner_route=platform_owner_route)

async def _owner_pre_handlers(ctx, msg, salon, chat, owner_mode):
    if owner_mode and msg.kind == "audio":
        lang = "en"
        if not msg.media_id or ctx.voice is None or not ctx.voice.enabled:
            await chat.text(t(lang, "voice_failed"))
            return True, msg
        await _voice_typing(ctx, msg.sender)
        heard = await _hear(ctx, msg, lang, outbound.salon_token(ctx, salon), salon["id"])
        text = guard.clean(heard)
        if not text:
            await chat.text(t(lang, "voice_failed"))
            return True, msg
        await outbound.update_inbound_text(ctx, text)
        msg = dataclasses.replace(msg, kind="text", text=text, media_id=None, reply_id=None)
    if owner_mode and msg.kind == "text" and guard.injection(msg.text or ""):
        await guard.strike(ctx.pool, msg.sender, "owner_agent_injection")
        await chat.text(t(smalltalk.language(msg.text or "", "en"), "owner_unrecognized"))
        return True, msg
    if owner_mode and msg.kind == "text" and owner.is_conversational_glance_pairing_request(msg.text or ""):
        # Pairing requests must reach the owner-only confirmation flow even if a
        # stale customer/onboarding session would otherwise route this message away.
        tz0 = ZoneInfo(salon["timezone"])
        await owner.handle(ctx, salon, msg.sender, msg.text or "", tz0, datetime.now(tz0))
        return True, msg
    if owner_mode and msg.kind == "interactive" and msg.reply_id and await owner.handle_tap(ctx, salon, msg.sender, msg.reply_id):
        return True, msg
    if owner_mode and msg.kind == "text" and await guard.owner_command(ctx, salon, msg.sender, msg.text or "", chat):
        return True, msg

    return False, msg

async def _owner_self_booking_guard(ctx, msg, salon, chat, owner_mode, registration_start):
    if owner_mode and msg.kind == "text" and msg.text and not registration_start:
        booking_request = _explicit_customer_booking(msg.text, [])
        if not booking_request and re.match(r"\s*(?:nataka|naomba|book|schedule)\b", msg.text, re.I):
            booking_request = _explicit_customer_booking(msg.text, await catalog(ctx, salon["id"]))
        if booking_request:
            lang = smalltalk.language(msg.text, "en")
            await chat.text(t(lang, "owner_self_identity", salon=salon["name"]))
            return True

    return False

async def _owner_text_route(ctx, msg, salon, chat, owner_mode, linked, explicit_owner_route, sess, registration_start):
    if owner_mode and (explicit_owner_route or sess is None) and not registration_start:
        if msg.kind == "text" and msg.text:
            tz0 = ZoneInfo(salon["timezone"])
            now0 = datetime.now(tz0)
            if (agent.enabled(ctx) and not owner.is_command(msg.text)
                    and await agent.owner_turn(ctx, salon, msg.sender, msg.text, tz0, now0, chat)):
                return True
            command = msg.text.strip().lower().strip(" ?.!")
            lang = smalltalk.language(msg.text, "en")
            if command in ("/id", "my id", "myid", "id"):
                await chat.text(t(lang, "my_id", id=msg.sender))
                return True
            if smalltalk.asks_help(msg.text):
                if await owner.handle(ctx, salon, msg.sender, msg.text, tz0, now0):
                    return True
                await chat.text(t(lang, "owner_help"))
                return True
            if smalltalk.asks_identity(msg.text):
                await _identity(ctx, msg, salon, linked, chat)
                return True
            if re.fullmatch(r"(?:prices?|price list|menu|bei|orodha ya bei)", command):
                await chat.text(t(lang, "prices", lines=menu(await catalog(ctx, salon["id"]))))
                return True
            if re.fullmatch(r"(?:hours?|opening hours|open hours|muda|saa za kufungua)", command):
                await chat.text(t(lang, "hours", lines=_hours(salon, lang)))
                return True
            if smalltalk.opener(msg.text) is not None:
                await chat.text(t(lang, "welcome", salon=salon["name"], example=example_for(await catalog(ctx, salon["id"]), lang)))
                return True
            tz0 = ZoneInfo(salon["timezone"])
            if await owner.owner_followup_is_pending(ctx, salon, msg.sender, msg.text):
                await chat.text(t(smalltalk.language(msg.text, "en"), "owner_unrecognized"))
                return True
            if owner.DELETE_REQUEST.search(msg.text):
                await chat.text(t(lang, "owner_business_delete"))
                return True
            if await owner.handle(ctx, salon, msg.sender, msg.text, tz0, datetime.now(tz0)):
                return True
        if explicit_owner_route or sess is None:
            lang = smalltalk.language(msg.text or "", "en")
            await chat.text(t(lang, "owner_unrecognized"))
            return True

    return False

async def _customer_pre_onboarding(ctx, msg, salon, chat, owner_mode, salon_context_selected):
    if (not owner_mode and salon_context_selected and msg.kind == "audio"
            and await guard.is_handoff(ctx.pool, salon["id"], msg.sender)):
        lang = await ctx.pool.fetchval(
            "SELECT lang FROM clients WHERE salon_id=$1::uuid AND wa_id=$2", salon["id"], msg.sender
        ) or "en"
        if msg.media_id and ctx.voice is not None and ctx.voice.enabled:
            await _voice_typing(ctx, msg.sender)
            heard = await _hear(ctx, msg, lang, outbound.salon_token(ctx, salon), salon["id"])
            if heard:
                text = guard.clean(heard)
                if text:
                    await outbound.update_inbound_text(ctx, text)
                    msg = dataclasses.replace(msg, kind="text", text=text, media_id=None, reply_id=None)
    if (not owner_mode and salon_context_selected and msg.kind == "text"
            and (sensitive_hit := guard.classify(msg.text or ""))
            and sensitive_hit[0] == "emergency"):
        await _handle_sensitive_text(ctx, salon, msg, chat, msg.text or "")
        return True, msg
    if salon_context_selected and await _handoff_before_onboarding(ctx, salon, msg.sender, chat, msg):
        return True, msg
    if (not owner_mode and salon_context_selected and msg.kind == "text" and
            await _handle_sensitive_text(ctx, salon, msg, chat, msg.text or "")):
        return True, msg
    if (not owner_mode and salon_context_selected and msg.kind == "text" and
            await _handle_walk_in_question(ctx, salon, msg, chat, msg.text or "")):
        return True, msg

    return False, msg

async def _onboarding_session_turn(ctx, msg, salon, chat, owner_mode, salon_context_selected, sess):
    if sess is not None:
        text, media = msg.text or "", ({"kind": "image"} if msg.kind == "image" else None)
        if msg.kind == "audio":
            lang = sess.get("lang") or "en"
            if not msg.media_id or ctx.voice is None or not ctx.voice.enabled:
                await chat.text(t(lang, "voice_failed"))
                return True, msg
            await _voice_typing(ctx, msg.sender)
            heard = await _hear(ctx, msg, lang, outbound.salon_token(ctx, salon), salon["id"])
            if heard is None:
                await chat.text(t(lang, "voice_failed"))
                return True, msg
            text = guard.clean(heard)
            if not text:
                await chat.text(t(lang, "voice_failed"))
                return True, msg
            await outbound.update_inbound_text(ctx, text)
            if not owner_mode and salon_context_selected and await _handle_sensitive_text(ctx, salon, msg, chat, text):
                return True, msg
            if not owner_mode and salon_context_selected and await _handle_walk_in_question(ctx, salon, msg, chat, text):
                return True, msg
            # If the owner cancels registration or asks to book as a customer,
            # let the normal text router handle the recognised speech.
            msg = dataclasses.replace(msg, kind="text", text=text, media_id=None, reply_id=None)
        if msg.kind == "text" and onboarding_chat.wants_cancel_registration(text):
            await onboarding_chat.advance(ctx, msg.sender, msg.phone_number_id, text, media)
            return True, msg
        if msg.kind == "text" and onboarding_chat.wants_customer_booking(text):
            await onboarding_chat.clear_session(ctx.pool, msg.sender)
        else:
            await onboarding_chat.advance(ctx, msg.sender, msg.phone_number_id, text, media)
            return True, msg
    return False, msg

async def _enter_conversation(ctx, msg, salon, linked, chat):
    salon, arrival = await _neutral_route(ctx, msg, salon, linked, chat)
    if salon is None:
        return True, salon, chat, msg
    await outbound.set_conversation_salon(ctx, salon["id"])
    if arrival:
        msg = dataclasses.replace(msg, kind="text", text="hi", reply_id=None)
    chat = Chat(ctx, salon, msg.sender)
    if msg.kind == "text" and (msg.text or "").strip().lower() in ("/id", "my id", "myid", "id"):
        lang = smalltalk.language(msg.text or "", "en")
        if owner.is_owner(salon, msg.sender):
            await chat.text(t(lang, "my_id", id=msg.sender))
        else:
            services = await catalog(ctx, salon["id"])
            await chat.text(t(lang, "assistant_help", salon=salon["name"], example=example_for(services, lang)))
        return True, salon, chat, msg
    if owner.is_owner(salon, msg.sender):
        lang = smalltalk.language(msg.text or "", "en")
        await chat.text(t(lang, "owner_unrecognized"))
        return True, salon, chat, msg
    return False, salon, chat, msg

async def _prepare_customer_turn(ctx, msg, salon, chat):
    client, st = await _load(ctx, salon["id"], msg.sender, msg.name)
    st = await _replay_aware_state(ctx, salon["id"], msg, st)
    lang = client["lang"]
    if msg.kind == "interactive" and msg.reply_id and msg.reply_id.startswith("cxl:"):
        tz = ZoneInfo(salon["timezone"])
        services = await catalog(ctx, salon["id"])
        await handle_cancel_tap(ctx, salon, client, st, services, tz, datetime.now(tz), chat, lang, msg.reply_id)
        return True, msg, st, lang, client
    if msg.kind == "interactive" and msg.reply_id and msg.reply_id.startswith("manualpay:"):
        tz = ZoneInfo(salon["timezone"])
        services = await catalog(ctx, salon["id"])
        await handle_manual_payment_tap(ctx, salon, client, st, services, tz, datetime.now(tz), chat, lang, msg.reply_id)
        return True, msg, st, lang, client
    if st.get("state") == "handoff":
        if await guard.is_handoff(ctx.pool, salon["id"], msg.sender):
            await reply(ctx, salon["id"], msg.sender, st, chat, guard.reply_for("waiting", lang))
            return True, msg, st, lang, client
        st = {key: value for key, value in st.items() if key not in ("state", "category")}
    if await _handle_sensitive_text(ctx, salon, msg, chat, msg.text or "", client, st):
        return True, msg, st, lang, client
    if await _handle_walk_in_question(ctx, salon, msg, chat, msg.text or "", client, st, state_replayed=True):
        return True, msg, st, lang, client
    st.setdefault("history", []).append({"role": "user", "text": msg.text or "", "ts": datetime.now(ZoneInfo(salon["timezone"])).isoformat()})
    if len(st["history"]) > guard.MAX_HISTORY * 2:
        st["history"] = st["history"][-guard.MAX_HISTORY * 2 :]
    if msg.kind == "audio" and msg.media_id and ctx.voice is not None and ctx.voice.enabled:
        await _voice_typing(ctx, msg.sender)
        heard = await _hear(ctx, msg, lang, outbound.salon_token(ctx, salon), salon["id"])
        if heard is None:
            await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, "voice_failed"))
            return True, msg, st, lang, client
        heard_text = guard.clean(heard)
        await outbound.update_inbound_text(ctx, heard_text)
        st["history"][-1]["text"] = heard_text
        msg = dataclasses.replace(msg, kind="text", text=heard_text, reply_id=None)
        if not owner.is_owner(salon, msg.sender) and await _handle_sensitive_text(ctx, salon, msg, chat, heard_text, client, st):
            return True, msg, st, lang, client
        if not owner.is_owner(salon, msg.sender) and await _handle_walk_in_question(
                ctx, salon, msg, chat, heard_text, client, st, state_replayed=True, user_message_recorded=True):
            return True, msg, st, lang, client
    if guard.injection(msg.text or ""):
        log.warning("prompt-injection attempt from %s: no model call", mask(msg.sender))
        await guard.strike(ctx.pool, msg.sender, "injection")
        services = await catalog(ctx, salon["id"])
        await reply(ctx, salon["id"], msg.sender, st, chat,
                     t(lang, "off_topic", salon=salon["name"], example=example_for(services, lang)))
        return True, msg, st, lang, client
    if msg.reply_id and msg.reply_id.startswith("ownerresume:"):
        match = re.fullmatch(r"ownerresume:(yes|no):([0-9a-fA-F-]{36})", msg.reply_id)
        if match:
            services = await catalog(ctx, salon["id"])
            tz = ZoneInfo(salon["timezone"])
            await resume_late_owner_booking(ctx, salon, client, st, services, tz, datetime.now(tz), chat,
                                            lang, match[2], match[1])
            return True, msg, st, lang, client
    if st.get("state") == "owner_check_pending":
        answer = (msg.text or "").strip().lower()
        if msg.kind == "text" and answer in {"cancel", "stop", "ghairi", "sitisha"}:
            if await cancel_owner_availability_request(ctx, salon, msg.sender, st, chat, lang):
                return True, msg, st, lang, client
        pending = await ctx.pool.fetchrow(
            "SELECT owner_check_status, owner_check_expires_at FROM bookings WHERE id=$1::uuid AND salon_id=$2::uuid",
            st.get("booking_id"), salon["id"])
        if pending and pending["owner_check_status"] == "approved":
            await owner_availability_response(ctx, salon, st["booking_id"], "yes")
            return True, msg, st, lang, client
        if (pending and pending["owner_check_status"] == "pending" and pending["owner_check_expires_at"]
                and pending["owner_check_expires_at"] <= datetime.now(ZoneInfo("UTC"))):
            await expire_owner_availability_checks(ctx)
            return True, msg, st, lang, client
        await reply(ctx, salon["id"], msg.sender, st, chat,
                     t(lang, "owner_manual_waiting", service=st.get("service_name") or "your booking",
                       when=st.get("held_when") or "your selected time", stylist=st.get("held_stylist") or "your stylist"))
        return True, msg, st, lang, client
    if st.get("state") == "owner_late_offer":
        answer = (msg.text or "").strip().lower()
        yes = answer in {"yes", "yeah", "yep", "yup", "okay", "ok", "sawa", "ndio", "ndiyo", "ndioyo"}
        no = answer in {"no", "nope", "hapana", "sio"}
        if yes or no:
            services = await catalog(ctx, salon["id"])
            tz = ZoneInfo(salon["timezone"])
            await resume_late_owner_booking(ctx, salon, client, st, services, tz, datetime.now(tz), chat,
                                            lang, st.get("owner_late_booking_id", ""), "yes" if yes else "no")
            return True, msg, st, lang, client
        if st.get("owner_late_booking_id"):
            st = {**st, "state": "asking"}
            await save_conversation_state(ctx, salon["id"], msg.sender, st)
    if msg.kind == "image" and msg.media_id and st.get("state") == "held" and st.get("booking_id"):
        acct = await payments.account(ctx.pool, salon["id"])
        if acct is not None and acct.get("manual"):
            guess = await _payment_screenshot(ctx, msg, outbound.salon_token(ctx, salon), payments.manual_provider(acct))
            if guess is None:
                await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, "till_photo_unreadable", salon=salon["name"]))
            else:
                await handle_till_claim(ctx, salon, client, st, chat, lang, "", extracted=guess)
                await _trace_vision_request(ctx, msg, salon, guess, "vision_payment_claim_unverified", grounded=None)
            return True, msg, st, lang, client
    if msg.kind == "image" and msg.media_id and ctx.vision is not None and ctx.vision.enabled:
        services = await catalog(ctx, salon["id"])
        service, vision_guess = await _see(ctx, msg, services, outbound.salon_token(ctx, salon))
        if service is None:
            body = t(lang, "photo_unclear", menu=menu(services))
            if vision_guess is not None:
                await _trace_vision_request(ctx, msg, salon, vision_guess, "vision_photo_unmatched", grounded=True,
                                            final_text=body)
            await reply(ctx, salon["id"], msg.sender, st, chat, body)
            return True, msg, st, lang, client
        st = {"state": "asking", "service_name": service["name"], "date": None, "window": None, "time": None, "history": st.get("history", [])}
        await save_conversation_state(ctx, salon["id"], msg.sender, st)
        body = t(lang, "photo_match", service=service["name"], price=service["price_kes"], mins=service["duration_min"])
        if vision_guess is not None:
            await _trace_vision_request(ctx, msg, salon, vision_guess, "vision_photo_match", grounded=True,
                                        final_text=body, state_after=st)
        await reply(ctx, salon["id"], msg.sender, st, chat, body)
        if not msg.text:
            return True, msg, st, lang, client
        msg = dataclasses.replace(msg, kind="text", reply_id=None)
    if msg.kind not in ("text", "interactive") or not msg.text:
        await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, "text_only"))
        return True, msg, st, lang, client

    return False, msg, st, lang, client

async def _dispatch_taps_and_held(ctx, msg, salon, client, st, chat, lang):
    tz = ZoneInfo(salon["timezone"])
    now = datetime.now(tz)
    services = await catalog(ctx, salon["id"])

    tap_id: str | None = None
    if msg.reply_id and msg.reply_id.startswith("slot:"):
        tap_id = msg.reply_id
    elif msg.text.strip() in ("1", "2", "3") and st.get("state") in ("offered", "held"):
        tap_id = f"num:{msg.text.strip()}"
    if tap_id and _tap_is_duplicate(st, tap_id, now):
        log.info("duplicate tap ignored %s %s", mask(msg.sender), tap_id)
        return True, tap_id, st, services, tz, now
    if msg.reply_id and msg.reply_id.startswith("late-"):
        await handle_late_tap(ctx, salon, client, st, services, tz, now, chat, lang, msg.reply_id)
        return True, tap_id, st, services, tz, now
    if msg.reply_id and msg.reply_id.startswith("visit-"):
        await handle_visit_tap(ctx, salon, client, st, tz, chat, lang, msg.reply_id)
        return True, tap_id, st, services, tz, now
    if msg.reply_id and msg.reply_id.startswith("wait-"):
        if await waitlist.handle_tap(ctx, salon, client, st, chat, lang, tz, msg.reply_id):
            return True, tap_id, st, services, tz, now
    if msg.reply_id and msg.reply_id.startswith("still-"):
        if await handle_still_tap(ctx, salon, client, st, chat, lang, tz, msg.reply_id):
            return True, tap_id, st, services, tz, now
    if st.get("state") in ("awaiting_feedback", "awaiting_feedback_detail"):
        if _visit_feedback_expired(st):
            st = {"history": st.get("history", [])}
            await save_conversation_state(ctx, salon["id"], msg.sender, st)
        elif (msg.text or "").strip() and not msg.reply_id and not msg.media_id:
            await _record_visit_feedback(ctx, salon, client, st, chat, lang, msg.text)
            return True, tap_id, st, services, tz, now
    if st.get("state") == "held" and tap_id:
        svc_name = next((s["name"] for s in services if s["id"] == st.get("service_id")), st.get("service_name") or "your booking")
        when = st.get("held_when") or "your booked time"
        stylist = st.get("held_stylist") or "your stylist"
        acct = await payments.account(ctx.pool, salon["id"])
        await reply(ctx, salon["id"], msg.sender, st, chat,
                     t(lang, "already_held", service=svc_name, when=when, stylist=stylist,
                       destination=payments.destination_label(acct, lang)))
        st["already_held_sent"] = True
        st["last_tap"] = {"id": tap_id, "at": now.isoformat()}
        await save_conversation_state(ctx, salon["id"], msg.sender, st)
        return True, tap_id, st, services, tz, now

    if st.get("state") == "held" and st.get("booking_id"):
        crow = await ctx.pool.fetchrow("SELECT status FROM bookings WHERE id=$1::uuid", st["booking_id"])
        if not crow or crow["status"] != "held":
            await save_conversation_state(ctx, salon["id"], msg.sender, {"history": st.get("history", [])})
            st = {"history": st.get("history", [])}
        else:
            quick_held_first = rule_extract(msg.text or "", now.date(), services, "held")
            if quick_held_first.intent != "cancel" and st.get("booking_id"):
                acct = await payments.account(ctx.pool, salon["id"])
                if acct is not None and acct.get("manual"):
                    await handle_till_claim(ctx, salon, client, st, chat, lang, msg.text or "")
                    return True, tap_id, st, services, tz, now
            strict = mpesa.normalize_msisdn(msg.text or "")
            embedded = mpesa.extract_msisdn(msg.text or "") if not strict else None
            number = strict or embedded
            if number:
                await pay(ctx, salon, st, services, tz, chat, lang, number, msg.text)
                return True, tap_id, st, services, tz, now
            if PAY_WORDS.match(msg.text or ""):
                await pay(ctx, salon, st, services, tz, chat, lang, st.get("phone") or mpesa.normalize_msisdn(msg.sender), msg.text)
                return True, tap_id, st, services, tz, now
            if mpesa.looks_like_phone_attempt(msg.text or ""):
                await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, "invalid_phone"))
                return True, tap_id, st, services, tz, now
            # Other text in the held state reaches the model below. The
            # payment instructions and phone-number validation remain here.

    return False, tap_id, st, services, tz, now

async def _resolve_and_dispatch_intent(ctx, msg, salon, client, st, chat, lang, services, tz, now, tap_id):
    if msg.reply_id and msg.reply_id.startswith("slot:") and msg.reply_id[5:].isdigit():
        res = Result(Extraction(intent="choose_slot", choice=int(msg.reply_id[5:]) + 1, language=lang), "button")
    elif msg.text.strip() in ("1", "2", "3") and st.get("state") == "offered":
        res = Result(Extraction(intent="choose_slot", choice=int(msg.text.strip()), language=lang), "button")
    else:
        where = screen.route(msg.text, services, st.get("state", "idle"), now.date())
        if where == "off" and agent.enabled(ctx) and any(h.get("role") == "assistant" for h in (st.get("history") or [])[-6:]):
            where = "model"      # short follow-ups need the model to read recent context
        if agent.enabled(ctx):
            lang = await _speak(ctx, client, lang, msg.text or "")
            if await agent.turn(ctx, salon, client, st, services, tz, now, chat, lang, msg):
                return
        if smalltalk.asks_help(msg.text or ""):
            lang = await _speak(ctx, client, lang, msg.text or "")
            await reply(ctx, salon["id"], msg.sender, st, chat,
                         t(lang, "assistant_help", salon=salon["name"], example=example_for(services, lang)))
            return
        if WAITLIST_WORDS.match(msg.text or "") and st.get("state") == "no_slots" and st.get("service_id") and st.get("date"):
            service = next((s for s in services if s["id"] == st["service_id"]), None)
            if service is not None:
                outcome = await waitlist.join(ctx.pool, salon["id"], client["id"], service["id"], date.fromisoformat(st["date"]))
                key = "waitlist_joined" if outcome == "joined" else "waitlist_already"
                await reply(ctx, salon["id"], chat.to, st, chat, t(lang, key, service=service["name"], day=st["date"]))
                return
        if st.get("state") == "held" and st.get("booking_id"):
            quick_held = rule_extract(msg.text or "", now.date(), services, "held")
            acct = await payments.account(ctx.pool, salon["id"])
            reminder = (payments.manual_instructions(lang, int(st.get("amount") or 0), acct, salon["name"])
                        if acct and acct.get("manual") else
                        t(lang, "remind_number", service=st.get("service_name") or "your booking",
                          when=st.get("held_when") or "your booked time",
                          stylist=st.get("held_stylist") or "your stylist", amount=st.get("amount") or 0))
            if quick_held.intent == "price_list":
                note = ""
                if int(salon["deposit_kes"]) > 0 and acct:
                    note = "\n\n" + payments.deposit_note(lang, int(salon["deposit_kes"]), acct)
                await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, "prices", lines=menu(services)) + note + "\n\n" + reminder)
                return
            if quick_held.intent == "hours":
                await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, "hours", lines=_hours(salon, lang)) + "\n\n" + reminder)
                return
            if quick_held.intent == "greeting":
                hello = smalltalk.opener(msg.text) or "Hi"
                await reply(ctx, salon["id"], msg.sender, st, chat,
                             f"{hello} " + t(lang, "welcome", salon=salon["name"], example=example_for(services, lang)) + "\n\n" + reminder)
                return
            if quick_held.intent != "cancel":
                if st.get("phone"):
                    svc_name = next((s["name"] for s in services if s["id"] == st.get("service_id")), st.get("service_name") or "your booking")
                    await reply(ctx, salon["id"], msg.sender, st, chat,
                                 t(lang, "already_held", service=svc_name,
                                   when=st.get("held_when") or "your booked time",
                                   stylist=st.get("held_stylist") or "your stylist",
                                   destination=payments.destination_label(acct, lang)))
                else:
                    await reply(ctx, salon["id"], msg.sender, st, chat, reminder)
                return
        pleasant = smalltalk.thanks(msg.text or "")
        if pleasant and st.get("state", "idle") == "idle" and rule_extract(msg.text or "", now.date(), services, "idle").intent in ("other", "greeting"):
            key, speaking = pleasant
            if speaking != lang:
                lang = speaking
                await ctx.pool.execute("UPDATE clients SET lang=$2 WHERE id=$1::uuid", client["id"], lang)
            await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, key))
            return
        if where == "off":
            log.info("screened out after model fallback: nothing to do with a salon (%d chars) text=%r", len(msg.text), (msg.text or "")[:120])
            lang = await _speak(ctx, client, lang, msg.text or "")
            await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, "off_topic", salon=salon["name"], example=example_for(services, lang)))
            return
        quick = rule_extract(msg.text, now.date(), services, st.get("state", "idle"))
        if where == "rules" or quick.intent == "greeting":
            res = Result(quick, "rules")
        else:
            res = await ctx.llm.extract(msg.text, today=now.date(), services=services, state=st.get("state", "idle"), history=st.get("history"),
                                        salon_id=salon["id"])
            if res.ex.intent == "other" and quick.intent == "book" and (quick.service or quick.date or quick.window or quick.time):
                res = Result(quick, "keywords")
    ex = res.ex
    log.info("understood intent=%s via %s%s %s %dms", ex.intent, res.source, " degraded" if res.degraded else "", res.model, res.ms)
    if ex.intent != "other" and ex.language != lang:
        lang = ex.language
        await ctx.pool.execute("UPDATE clients SET lang=$2 WHERE id=$1::uuid", client["id"], lang)

    hello = smalltalk.opener(msg.text)
    if hello and ex.intent == "other" and smalltalk.detect(msg.text)[1]:
        ex = Extraction(intent="greeting", language=lang)
    if hello and ex.intent != "greeting":
        await reply(ctx, salon["id"], msg.sender, st, chat, hello)

    env = (ctx, salon, client, st, services, tz, now, chat, lang)
    if ex.intent == "cancel":
        await cancel_or_ask(*env)
    elif ex.intent == "price_list":
        note = ""
        acct = await payments.account(ctx.pool, salon["id"])
        if int(salon["deposit_kes"]) > 0 and acct:
            note = "\n\n" + payments.deposit_note(lang, int(salon["deposit_kes"]), acct)
        await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, "prices", lines=menu(services)) + note)
    elif ex.intent == "hours":
        await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, "hours", lines=_hours(salon, lang)))
    elif ex.intent == "greeting":
        if await ctx.pool.fetchval("SELECT 1 FROM bookings WHERE client_id=$1::uuid AND (starts_at < now() OR status IN ('confirmed','no_show')) LIMIT 1", client["id"]):
            await reply(ctx, salon["id"], msg.sender, st, chat, f"{hello or smalltalk.opener('hi')} " + t(lang, "welcome_back_ask", example=example_for(services, lang)))
        else:
            await reply(ctx, salon["id"], msg.sender, st, chat, f"{hello or smalltalk.opener('hi')} " + t(lang, "welcome", salon=salon["name"], example=example_for(services, lang)))
    elif ex.intent in ("book", "choose_slot"):
        await book(*env, ex=ex, tap_id=tap_id)
    else:
        lang = await _speak(ctx, client, lang, msg.text or "")
        key = "fallback_degraded" if res.degraded else "fallback"
        await reply(ctx, salon["id"], msg.sender, st, chat, t(lang, key, salon=salon["name"], example=example_for(services, lang)))


async def _handle(ctx, msg: Message) -> None:
    """Route one message: pairing and test-mode pre-routes, salon and owner
    resolution, onboarding, then the customer booking conversation. Each
    phase lives in its own helper above; this function only sequences them."""
    platform_sender = platform.is_platform(ctx.settings, msg.sender)
    if await _glance_pairing_pre_route(ctx, msg):
        return
    msg, platform_sender, test_customer, handled = await _apply_customer_test_mode(ctx, msg, platform_sender)
    if handled:
        return
    route = await _resolve_salon_route(ctx, msg, platform_sender)
    if route.handled:
        return
    salon, linked, msg = route.salon, route.linked, route.msg
    explicit_owner_route, platform_owner_route = route.explicit_owner_route, route.platform_owner_route
    if isinstance(salon["open_hours"], str):
        salon["open_hours"] = json.loads(salon["open_hours"])
    chat = Chat(ctx, salon, msg.sender)
    owner_mode = owner.is_owner(salon, msg.sender)
    salon_context_selected = bool(msg.test_salon_id) or owner_mode or await _customer_has_selected_salon(ctx, msg, salon, linked)
    if salon_context_selected:
        await outbound.set_conversation_salon(ctx, salon["id"])
    handled, msg = await _owner_pre_handlers(ctx, msg, salon, chat, owner_mode)
    if handled:
        return
    if test_customer:
        from .customer_test_mode import escalation_only_response
        await escalation_only_response(ctx, msg, salon, chat)
        return

    sess = await onboarding_chat.load_session(ctx.pool, msg.sender)
    registration_start = _registration_start(msg)

    if await _owner_self_booking_guard(ctx, msg, salon, chat, owner_mode, registration_start):
        return
    if await _owner_text_route(ctx, msg, salon, chat, owner_mode, linked, explicit_owner_route, sess, registration_start):
        return
    if platform_owner_route and registration_start:
        await outbound.send_plain(ctx, msg.sender, platform.help_text(smalltalk.language(msg.text or "", "en")))
        return
    handled, msg = await _customer_pre_onboarding(ctx, msg, salon, chat, owner_mode, salon_context_selected)
    if handled:
        return
    handled, msg = await _onboarding_session_turn(ctx, msg, salon, chat, owner_mode, salon_context_selected, sess)
    if handled:
        return
    if owner_mode and not registration_start:
        lang = smalltalk.language(msg.text or "", "en")
        await chat.text(t(lang, "owner_unrecognized"))
        return
    if _registration_start(msg):
        await onboarding_chat.begin(ctx, msg.sender, msg.phone_number_id, msg.text or "")
        return
    handled, salon, chat, msg = await _enter_conversation(ctx, msg, salon, linked, chat)
    if handled:
        return
    handled, msg, st, lang, client = await _prepare_customer_turn(ctx, msg, salon, chat)
    if handled:
        return
    handled, tap_id, st, services, tz, now = await _dispatch_taps_and_held(ctx, msg, salon, client, st, chat, lang)
    if handled:
        return
    await _resolve_and_dispatch_intent(ctx, msg, salon, client, st, chat, lang, services, tz, now, tap_id)


async def _voice_typing(ctx, to: str) -> None:
    """Show progress during slower speech-model starts where the channel supports it."""
    try:
        await ctx.wa.typing(to)
    except Exception:
        pass


async def _hear(ctx, msg: Message, lang: str, token: str, salon_id: str | None = None) -> str | None:
    """Voice note -> text. Swahili speakers are known by their earlier messages; otherwise the model works out the language itself."""
    got = await ctx.wa.download_media(token, msg.media_id)
    if got is None:
        return None
    heard = await ctx.voice.transcribe(got[0], got[1], "swh_Latn" if lang == "sw" else None, salon_id=salon_id)
    return heard.text if heard else None


async def _see(ctx, msg: Message, services: list[dict], token: str) -> tuple[dict | None, object | None]:
    """Photo -> one of this salon's services, or None. The model suggests; the menu decides."""
    got = await ctx.wa.download_media(token, msg.media_id, max_bytes=4_000_000)
    if got is None:
        return None, None
    guess = await ctx.vision.match(got[0], got[1], [s["name"] for s in services], msg.text)
    if guess is None:
        return None, None
    log.info("photo matched to a service via %s in %d ms (confidence %.2f)", guess.model, guess.ms, guess.confidence)
    return (match_service(guess.service, services) if guess.confidence >= 0.5 else None), guess


async def _trace_vision_request(ctx, msg: Message, salon: dict, guess, outcome: str, *, grounded: bool | None,
                               final_text: str | None = None, state_after: dict | None = None) -> None:
    """Attach a vision call to the same protected trace as the photo and customer-facing result."""
    mid = outbound.current_message_id()
    if not mid:
        return
    if final_text is None:
        row = await ctx.pool.fetchrow(
            "SELECT body FROM conversation_trace_replies WHERE message_id=$1 ORDER BY sequence DESC LIMIT 1", mid)
        final_text = row["body"] if row is not None else None
    from .agent import _trace
    request = {
        "task": "photo_understanding", "backend": guess.backend, "model_id": guess.model,
        "endpoint": guess.endpoint, "request_id": guess.request_id or None, "latency_ms": guess.ms,
    }
    await _trace(
        ctx, mid=mid, salon=salon, sender=mask(msg.sender), user_text=msg.text or "[photo]",
        steps=[], final_text=final_text, buttons=None, state_after=state_after, outcome=outcome,
        grounded=grounded, problems=[], model=(guess.backend, guess.model), calls=1, ms=guess.ms,
        model_requests=[request],
    )


async def _payment_screenshot(ctx, msg: Message, token: str, expected_provider: str):
    """Extract an unverified claim from an image; never treat it as payment confirmation."""
    if ctx.vision is None or not ctx.vision.enabled:
        return None
    got = await ctx.wa.download_media(token, msg.media_id, max_bytes=4_000_000)
    if got is None:
        return None
    return await ctx.vision.extract_payment(got[0], got[1], expected_provider)


async def _speak(ctx, client: dict, lang: str, text: str) -> str:
    """The language this message is written in, persisted when it changed. Stops one
    Swahili greeting from pinning every later English reply to Swahili."""
    speaking = smalltalk.language(text, lang)
    if speaking != lang:
        await ctx.pool.execute("UPDATE clients SET lang=$2 WHERE id=$1::uuid", client["id"], speaking)
    return speaking


def _hours(salon: dict, lang: str) -> str:
    out = []
    for k in DAY_KEYS:
        v = salon["open_hours"].get(k)
        out.append(f"{k.capitalize()}: {v[0]}-{v[1]}" if v else f"{k.capitalize()}: {t(lang, 'closed')}")
    return "\n".join(out)




