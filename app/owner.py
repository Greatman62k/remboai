"""Business owner actions use a small fixed vocabulary matched by code. Owner messages stay in the
owner role; customer booking tests require a separate sender account."""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import asyncpg

from .names import LABEL
from . import glance_owner, mpesa, payments, smalltalk, waitlist
from .channels import outbound
from .contact import display_contact
from .availability import day_slots
from .bookings import busy_times
from .messages import ensure_help_hint, t
from .reminders import cancel_reminders, schedule_reminders
from .timeparse import parse_day, parse_time
from .channels.whatsapp import mask

log = logging.getLogger("rembo.owner")
SUMMARY_HOUR = 20

HELP = re.compile(r"^\s*(help|menu|msaada|\?)\W*$", re.I)
LIST = re.compile(r"^\s*(today|tomorrow|leo|kesho|bookings?|schedule|ratiba|miadi)\b", re.I)
NOSHOW = re.compile(r"^\s*(noshow|no.show|no_show|missed|mhudhurio)\s+#?(\d{1,2})\W*$", re.I)
BLOCK = re.compile(r"^\s*(block|close|funga)\b(.*)$", re.I | re.S)
UNBLOCK = re.compile(r"^\s*(unblock|reopen|open|fungua)\b(.*)$", re.I | re.S)
CANCEL = re.compile(r"^\s*(cancel|ghairi)\s+#?(\d{1,2})\W*$", re.I)
CANCEL_WHO = re.compile(r"^\s*(cancel|ghairi)\s+(\+?[\d][\d\s\-]{5,18})\W*$", re.I)
MOVE = re.compile(r"^\s*(move|hamisha|sogeza)\s+(\S+)\s+(.+)$", re.I | re.S)
LATE = re.compile(r"^\s*(late|chelewa)\s+(.+?)\s+(\d{1,3})\s*$", re.I | re.S)
INVITE = re.compile(r"^\s*(invite|mwaliko|share|qr(?:\s*code)?|msimbo(?:\s*qr)?)\W*$", re.I)
KEEP = re.compile(r"^\s*(keep|endelea)\W*$", re.I)
DELETE_REQUEST = re.compile(
    r"\b(?:(?:delete|remove|terminate|close|shut down|deactivate|cancel|futa|ondoa|sitisha)\s+"
    r"(?:my|the|this|our)?\s*(?:business|salon|barbershop|kinyozi|biashara|saluni)|"
    r"(?:my|the|this|our)?\s*(?:business|salon|barbershop|kinyozi|biashara|saluni)\s+"
    r"(?:delete|remove|terminate|close|shut down|deactivate|cancel|futa|ondoa|sitisha))\b", re.I)
DEPOSIT = re.compile(r"^\s*(deposit|amana)\b\s*(.*?)\s*$", re.I | re.S)
PAYMENT = re.compile(r"^\s*(payment|malipo)\b\s*(.*?)\s*$", re.I | re.S)
SUMMARY = re.compile(r"^\s*(summary|muhtasari)\W*$", re.I)
PENDING_PAYMENTS = re.compile(r"^\s*(pending payments?|pending deposits?|unconfirmed payments?|malipo yanayosubiri)\W*$", re.I)
OWNER_LIST_PAGE = 10      # prompts sent for one 'pending payments'
AREA = re.compile(r"^\s*(area|eneo)\b\s*(.*)$", re.I | re.S)
_AREA_CLEAR = {"clear", "remove", "none", "delete", "futa", "ondoa"}
WALK_INS = re.compile(r"^\s*(walk[\s-]*ins?)\b(?:\s+(.*))?$", re.I | re.S)
TILL_TAP = re.compile(r"^till:(yes|no):([0-9a-fA-F-]{36})$")
PAYDEST_TAP = re.compile(r"^paydest:(yes|no):([0-9a-fA-F-]{36})$")
PAYDEST_TTL_MIN = 10
AVAILABILITY_TAP = re.compile(r"^availability:(yes|no):([0-9a-fA-F-]{36})$")
SWAHILI = re.compile(r"\b(leo|kesho|ratiba|miadi|funga|fungua|ghairi|muhtasari|msaada|kiungo|chelewa|hamisha|sogeza|amana|jumatatu|jumanne|jumatano|alhamisi|ijumaa|jumamosi|jumapili)\b", re.I)
RANGE = re.compile(r"(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)\s*(?:-|–|to|hadi|mpaka)\s*(\d{1,2}(?::\d{2})?\s*(?:am|pm)?)", re.I)
_DATE_ONLY = re.compile(r"^\s*(?:today|tomorrow|leo|kesho(?:\s+kutwa)?)\s*[?.!]*$", re.I)
_CUSTOMER_SHORT_REPLY = re.compile(
    r"^\s*(?:yes|yeah|yep|yup|no|nope|nah|ok(?:ay)?|sawa|ndiyo|ndio|hapana|sio|"
    r"[1-3]|first|second|third|the first|the second|the third|this one|that one)\s*[?.!]*$", re.I)
_CUSTOMER_QUESTION = re.compile(
    r"\b(?:which|what)\s+(?:day|date|time|service)\b|\bday\s+(?:works|would be|is convenient)\b|"
    r"\bwhen\s+(?:would|works|is)\b|\bsiku gani\b|\btarehe gani\b|\blini\b|"
    r"\b(?:would|do) you like to book\b|\bwhich one works\b|\bpreferred time\b", re.I)


def is_owner(salon: dict, sender: str) -> bool:
    return bool(salon.get("owner_wa_id")) and salon["owner_wa_id"] == sender


def is_conversational_glance_pairing_request(text: str) -> bool:
    return glance_owner.is_conversational_pairing_request(text)


def is_glance_pairing_request(text: str) -> bool:
    return glance_owner.is_pairing_request(text)


async def handle_glance_pairing_reply(ctx, sender: str, bot_id: str, text: str,
                                     *, salon_selector: str | None = None) -> bool:
    return await glance_owner.handle_pairing_reply(
        ctx, sender, bot_id, text, salon_selector=salon_selector)


async def handle_glance_pairing_request(ctx, sender: str, bot_id: str, text: str,
                                       *, salon_selector: str | None = None) -> bool:
    return await glance_owner.handle_pairing_request(
        ctx, sender, bot_id, text, salon_selector=salon_selector)


def is_command(text: str) -> bool:
    """Return whether owner text must bypass the model and run in a guarded code flow."""
    if (text or "").strip().lower().strip(" ?.! ") in ("/id", "my id", "myid", "id"):
        return True
    if glance_owner.is_command(text):
        return True
    if is_conversational_glance_pairing_request(text):
        return True
    return any(pattern.match(text or "") for pattern in (
        KEEP, DEPOSIT, PAYMENT, PENDING_PAYMENTS, NOSHOW, CANCEL, CANCEL_WHO,
        MOVE, LATE, BLOCK, UNBLOCK, WALK_INS,
    ))


async def owner_followup_is_pending(ctx, salon: dict, sender: str, text: str) -> bool:
    """Keep short replies with the owner's latest agent prompt when owner and customer share a chat."""
    if not _CUSTOMER_SHORT_REPLY.fullmatch(text or ""):
        return False
    raw = await ctx.pool.fetchval(
        "SELECT state FROM conversations WHERE salon_id=$1::uuid AND wa_id=$2", salon["id"], sender)
    state = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    if not isinstance(state, dict):
        return False
    history, owner_at = state.get("owner_history"), state.get("owner_history_at")
    if not isinstance(history, list) or not history or not isinstance(history[-1], dict):
        return False
    if history[-1].get("role") != "assistant" or not owner_at:
        return False
    try:
        owner_stamp = datetime.fromisoformat(owner_at) if isinstance(owner_at, str) else owner_at
        if owner_stamp.tzinfo is None:
            owner_stamp = owner_stamp.replace(tzinfo=ZoneInfo("UTC"))
        owner_stamp = owner_stamp.astimezone(ZoneInfo("UTC"))
        age = (datetime.now(ZoneInfo("UTC")) - owner_stamp).total_seconds()
        if not 0 <= age <= 600:
            return False
        customer_history = state.get("history")
        last_customer = next((h for h in reversed(customer_history or [])
                              if isinstance(h, dict) and h.get("role") == "assistant"), None)
        if last_customer and last_customer.get("ts"):
            customer_stamp = datetime.fromisoformat(last_customer["ts"])
            if customer_stamp.tzinfo is None:
                customer_stamp = customer_stamp.replace(tzinfo=ZoneInfo("UTC"))
            if customer_stamp.astimezone(ZoneInfo("UTC")) > owner_stamp:
                return False
    except (TypeError, ValueError):
        return False
    return True


async def customer_followup_is_pending(ctx, salon: dict, sender: str, text: str) -> bool:
    """Route short answers to whichever owner/customer prompt was most recently sent."""
    is_date = bool(_DATE_ONLY.fullmatch(text or ""))
    if not is_date and not _CUSTOMER_SHORT_REPLY.fullmatch(text or ""):
        return False
    raw = await ctx.pool.fetchval(
        "SELECT state FROM conversations WHERE salon_id=$1::uuid AND wa_id=$2", salon["id"], sender)
    state = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    if not isinstance(state, dict):
        return False
    history = state.get("history")
    if not isinstance(history, list):
        return False
    last = next((h for h in reversed(history) if isinstance(h, dict) and h.get("role") == "assistant"), None)
    if not last or not last.get("ts"):
        return False
    try:
        stamp = datetime.fromisoformat(last["ts"])
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=ZoneInfo("UTC"))
        customer_stamp = stamp.astimezone(ZoneInfo("UTC"))
        age = (datetime.now(ZoneInfo("UTC")) - customer_stamp).total_seconds()
    except (TypeError, ValueError):
        return False
    if not 0 <= age <= 600:
        return False

    owner_history = state.get("owner_history")
    owner_at = state.get("owner_history_at")
    if (isinstance(owner_history, list) and owner_history and isinstance(owner_history[-1], dict)
            and owner_history[-1].get("role") == "assistant" and owner_at):
        try:
            owner_stamp = datetime.fromisoformat(owner_at) if isinstance(owner_at, str) else owner_at
            if owner_stamp.tzinfo is None:
                owner_stamp = owner_stamp.replace(tzinfo=ZoneInfo("UTC"))
            if owner_stamp.astimezone(ZoneInfo("UTC")) >= customer_stamp:
                return False
        except (TypeError, ValueError):
            pass
    if state.get("state") not in (None, "", "idle"):
        return True
    return bool(_CUSTOMER_QUESTION.search(str(last.get("text") or "")))


def _clock(s: str) -> time | None:
    s = s.strip()
    return parse_time(s) or (parse_time("at " + s) if s.isdigit() else None)


def parse_range(text: str) -> tuple[time, time] | None | bool:
    """None: no range in the text. False: there is one but it is unusable. Otherwise (start, end)."""
    m = RANGE.search(re.sub(r"\d{4}-\d{2}-\d{2}", " ", text))
    if not m:
        return None
    a, b = _clock(m[1]), _clock(m[2])
    return (a, b) if a and b and b > a else False


def _label(day: date, today: date, lang: str) -> str:
    if day == today:
        return "leo" if lang == "sw" else "today"
    if day == today + timedelta(days=1):
        return "kesho" if lang == "sw" else "tomorrow"
    return day.strftime("%a %d %b")


async def _say(ctx, salon: dict, to: str, body: str) -> None:
    mid = outbound.current_message_id()
    if mid:
        raw = await ctx.pool.fetchval(
            "SELECT state FROM conversations WHERE salon_id=$1::uuid AND wa_id=$2", salon["id"], to)
        try:
            state = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        except (TypeError, ValueError):
            state = {}
        if not isinstance(state, dict):
            state = {}
        previous = state.get("owner_help_hint_at") or state.get("owner_history_at")
        recent = False
        if previous:
            try:
                stamp = datetime.fromisoformat(previous) if isinstance(previous, str) else previous
                if stamp.tzinfo is None:
                    stamp = stamp.replace(tzinfo=ZoneInfo("UTC"))
                recent = 0 <= (datetime.now(ZoneInfo("UTC")) - stamp.astimezone(ZoneInfo("UTC"))).total_seconds() <= 600
            except (TypeError, ValueError):
                recent = False
        if not recent:
            body = ensure_help_hint(body, smalltalk.language(body, "en"))
        now = datetime.now(ZoneInfo("UTC")).isoformat()
        await ctx.pool.execute(
            "INSERT INTO conversations (salon_id, wa_id, state) VALUES ($1::uuid,$2,$3::jsonb) "
            "ON CONFLICT (salon_id, wa_id) DO UPDATE SET state=COALESCE(conversations.state,'{}'::jsonb) || EXCLUDED.state, updated_at=now()",
            salon["id"], to, json.dumps({"owner_help_hint_sent": True, "owner_help_hint_at": now}))
    await outbound.send_text(ctx, salon, to, body)


async def send_qr_sticker(ctx, to: str, link: str, shop: str) -> None:
    """The printable QR door sticker for an invite link, sent as an image. Telegram only for now (WhatsApp needs a media
    upload that is not built); best effort, because the link in the text message already works on its own."""
    from .channels import invites as _invites
    if _invites.channel_of(to) != "tg" or not link.startswith("https://"):
        return
    try:
        await outbound.send_photo(ctx, to, _invites.sticker_png(link, shop), f"Scan to book at {shop}")
    except Exception:
        log.warning("could not send the QR sticker", exc_info=True)


async def invite_link(ctx, salon: dict, to: str) -> str:
    """The owner's customer invite link. On Telegram the printable QR door sticker is sent first, as an image;
    on WhatsApp (no image upload yet) the link alone is returned, and it carries the same slug."""
    from . import binding as _binding
    from .channels import invites as _invites
    slug = await _binding.ensure_slug(ctx.pool, salon["id"], salon["name"])
    channel = _invites.channel_of(to)
    from .channels.telegram import bot_username as _bot_username
    username = await _bot_username(getattr(ctx, "wa", None)) if channel == "tg" else None
    number = getattr(ctx.settings, "central_whatsapp_number", "") if channel == "wa" else ""
    link = _invites.invite_for(channel, slug, username=username, number=number)
    await send_qr_sticker(ctx, to, link, salon["name"])
    return link


async def _bookings(ctx, salon: dict, day: date, tz: ZoneInfo) -> list[dict]:
    start = datetime.combine(day, time(0), tz)
    rows = await ctx.pool.fetch(
        "SELECT b.id::text, b.starts_at, b.status, sv.name AS service, c.name AS client, c.wa_id AS phone, "
        "(SELECT sum(amount_kes) FROM payments p WHERE p.booking_id=b.id AND p.status='paid') AS paid "
        "FROM bookings b JOIN services sv ON sv.id=b.service_id JOIN clients c ON c.id=b.client_id "
        "WHERE b.salon_id=$1::uuid AND b.status IN ('confirmed','held') AND b.starts_at >= $2 AND b.starts_at < $3 "
        "AND (b.status='confirmed' OR b.hold_expires_at > now()) ORDER BY b.starts_at", salon["id"], start, start + timedelta(days=1))
    return [dict(r) for r in rows]


def _lines(rows: list[dict], tz: ZoneInfo, lang: str) -> str:
    out = []
    for i, r in enumerate(rows, 1):
        if r["paid"]:
            pay = t(lang, "owner_paid", amount=r["paid"])
        elif r["status"] == "held":
            pay = t(lang, "owner_unpaid")
        else:
            pay = t(lang, "owner_no_deposit_recorded")
        out.append(t(lang, "owner_line", n=i, time=r["starts_at"].astimezone(tz).strftime("%H:%M"), service=r["service"],
                     client=r["client"] or "customer", phone=display_contact(r["phone"]), pay=pay))
    return "\n".join(out)


async def _remember_list(ctx, salon: dict, owner: str, rows: list[dict], user_text: str | None = None,
                        response: str | None = None) -> None:
    raw = await ctx.pool.fetchval("SELECT state FROM conversations WHERE salon_id=$1::uuid AND wa_id=$2", salon["id"], owner)
    state = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    state = state if isinstance(state, dict) else {}
    state["owner_list"] = [r["id"] for r in rows]
    if user_text is not None and response is not None:
        history = state.get("owner_history")
        history = list(history) if isinstance(history, list) else []
        history.extend([
            {"role": "user", "content": user_text[:300]},
            {"role": "assistant", "content": response[:500]},
        ])
        state["owner_history"] = history[-6:]
        state["owner_history_at"] = datetime.now(ZoneInfo("UTC")).isoformat()
    await ctx.pool.execute(
        "INSERT INTO conversations (salon_id, wa_id, state) VALUES ($1::uuid,$2,$3::jsonb) "
        "ON CONFLICT (salon_id, wa_id) DO UPDATE SET state=COALESCE(conversations.state,'{}'::jsonb) || EXCLUDED.state, updated_at=now()",
        salon["id"], owner, json.dumps(state))


async def handle(ctx, salon: dict, to: str, text: str, tz: ZoneInfo, now: datetime) -> bool:
    """Run a salon-owner command. Unknown owner text stays in owner mode."""
    if not is_owner(salon, to):
        return False
    if await glance_owner.handle_command(ctx, salon, to, text):
        return True
    if glance_owner.is_conversational_pairing_request(text) and not to.startswith("tg:"):
        await _say(ctx, salon, to,
                   "For security, start Glance pairing from your authenticated Telegram owner chat. "
                   "You can ask naturally there; no command is needed.")
        return True
    if await glance_owner.handle_conversational_pairing_request(ctx, salon, to, text):
        return True
    today, lang = now.date(), "sw" if SWAHILI.search(text) else "en"
    say = lambda body: _say(ctx, salon, to, body)  # noqa: E731

    if HELP.match(text):
        await say(t(lang, "owner_help"))
        return True
    if m := WALK_INS.match(text):
        await _walk_ins_policy(ctx, salon, to, m[2] or "", lang)
        return True
    if PENDING_PAYMENTS.match(text):
        await _pending_manual_claims(ctx, salon, to, tz, lang)
        return True
    if KEEP.match(text):
        await ctx.pool.execute("UPDATE salons SET inactivity_warned_at=NULL, inactivity_final_at=NULL WHERE id=$1::uuid", salon["id"])
        await say(t(lang, "owner_kept", salon=salon["name"]))
        return True
    if m := PAYMENT.match(text):
        await _payment_destination(ctx, salon, to, m[2], lang)
        return True
    if m := AREA.match(text):
        await _area(ctx, salon, to, m[2], lang)
        return True
    if m := DEPOSIT.match(text):
        await _deposit(ctx, salon, to, m[2], lang)
        return True
    if INVITE.match(text):
        await say(t(lang, "owner_invite", link=await invite_link(ctx, salon, to)))
        return True
    if SUMMARY.match(text):
        await say(await summary_text(ctx, salon, tz, now, lang))
        return True
    if m := NOSHOW.match(text):
        await _noshow(ctx, salon, to, int(m[2]), tz, lang)
        return True
    if m := CANCEL.match(text):
        await _cancel(ctx, salon, to, int(m[2]), tz, lang)
        return True
    if m := CANCEL_WHO.match(text):
        await _cancel_who(ctx, salon, to, m[2], tz, lang)
        return True
    if m := MOVE.match(text):
        await _move_who(ctx, salon, to, m[2], m[3], tz, today, lang)
        return True
    if m := LATE.match(text):
        await _late(ctx, salon, to, m[2], m[3], tz, today, lang)
        return True
    if m := BLOCK.match(text):
        await _block(ctx, salon, to, m[2], tz, today, lang)
        return True
    if m := UNBLOCK.match(text):
        await _unblock(ctx, salon, to, m[2], tz, today, lang)
        return True
    if LIST.match(text):
        day = parse_day(text, today) or today
        rows = await _bookings(ctx, salon, day, tz)
        label = _label(day, today, lang)
        response = t(lang, "owner_day", label=label, lines=_lines(rows, tz, lang)) if rows else t(lang, "owner_none", label=label)
        await _remember_list(ctx, salon, to, rows, user_text=text, response=response)
        await say(response)
        return True
    return False


async def handle_tap(ctx, salon: dict, sender: str, reply_id: str) -> bool:
    """An owner's tap on a manual-claim confirm request. Only the owner's tap counts;
    anything else falls through to the customer flow."""
    if await glance_owner.handle_tap(ctx, salon, sender, reply_id):
        return True
    availability = AVAILABILITY_TAP.match(reply_id or "")
    if availability:
        if not is_owner(salon, sender):
            return False
        from .booking_flow import owner_availability_response
        result = await owner_availability_response(ctx, salon, availability[2], availability[1].lower())
        key = "owner_manual_stale" if result in ("stale", "timeout") else "owner_manual_response_saved"
        await _say(ctx, salon, sender, t("en", key))
        return True
    change = PAYDEST_TAP.match(reply_id or "")
    if change:
        if not is_owner(salon, sender):
            return False
        await _answer_payment_change(ctx, salon, sender, change[1].lower(), change[2])
        return True
    m = TILL_TAP.match(reply_id or "")
    if not m or not is_owner(salon, sender):
        return False
    answer, pay_id = m[1].lower(), m[2]
    if answer == "yes":
        status, bid = await payments.confirm_manual_claim(ctx.pool, pay_id, salon["id"])
        if status == "confirmed":
            await _announce_manual(ctx, bid, pay_id)
        elif status == "unavailable":
            await _say(ctx, salon, sender, t("en", "till_owner_slot_unavailable"))
            await _tell_verified_slot_unavailable(ctx, salon, bid, pay_id)
        elif status == "already":
            await _say(ctx, salon, sender, t("en", "till_owner_already"))
        else:
            await _say(ctx, salon, sender, t("en", "till_owner_closed"))
    else:
        status, bid = await payments.decline_manual_claim(ctx.pool, pay_id, salon["id"])
        if status == "declined":
            await _say(ctx, salon, sender, t("en", "till_owner_recorded"))
            await _tell_declined(ctx, salon, bid)
        elif status == "already":
            await _say(ctx, salon, sender, t("en", "till_owner_already"))
        else:
            await _say(ctx, salon, sender, t("en", "till_owner_closed"))
    return True


async def _pending_manual_claims(ctx, salon: dict, to: str, tz: ZoneInfo, lang: str) -> None:
    """Rebuild actionable owner prompts from the durable rows: availability questions first (they expire soonest), then payment claims,
    including those whose hold has lapsed. At most OWNER_LIST_PAGE are sent, so a long queue is never a flood; answer them and ask again."""
    checks = await ctx.pool.fetch(
        "SELECT b.id::text AS booking_id, b.starts_at, b.owner_check_expires_at, c.name AS client_name, c.wa_id AS client_id, "
        "sv.name AS service_name, st.name AS staff_name FROM bookings b JOIN clients c ON c.id=b.client_id "
        "JOIN services sv ON sv.id=b.service_id JOIN staff st ON st.id=b.staff_id "
        "WHERE b.salon_id=$1::uuid AND b.status='held' AND b.owner_check_status='pending' AND b.owner_check_expires_at > now() "
        "ORDER BY b.owner_check_expires_at, b.id", salon["id"])
    rows = await ctx.pool.fetch(
        "SELECT p.id::text AS payment_id, p.amount_kes, p.provider, p.mpesa_receipt, p.claim_ref, p.status AS payment_status, "
        "r.expected_amount, r.received_amount, "
        "b.status AS booking_status, b.starts_at, c.name AS client_name, c.wa_id AS client_id, sv.name AS service_name "
        "FROM payments p JOIN bookings b ON b.id=p.booking_id JOIN clients c ON c.id=b.client_id "
        "JOIN services sv ON sv.id=b.service_id LEFT JOIN payment_reviews r ON r.payment_id=p.id "
        "WHERE p.salon_id=$1::uuid AND p.method='manual' AND p.status IN ('pending','review') "
        "ORDER BY p.created_at, p.id", salon["id"])
    if not rows and not checks:
        await _say(ctx, salon, to, t(lang, "owner_pending_none"))
        return
    total = len(checks) + len(rows)
    room = OWNER_LIST_PAGE
    if total > room:
        await _say(ctx, salon, to, t(lang, "owner_pending_summary", total=total, checks=len(checks), claims=len(rows), shown=room))
    now = datetime.now(ZoneInfo("UTC"))
    for check in checks[:room]:
        mins = max(1, int((check["owner_check_expires_at"] - now).total_seconds() // 60))
        body = t("en", "owner_manual_check", client=check["client_name"] or "customer", service=check["service_name"],
                 when=check["starts_at"].astimezone(tz).strftime("%a %d %b %H:%M"), stylist=check["staff_name"])
        await outbound.send_buttons(ctx, salon, to, body + "\n" + t(lang, "owner_pending_check_left", mins=mins),
                                    [(f"availability:yes:{check['booking_id']}", "Available"), (f"availability:no:{check['booking_id']}", "Unavailable")])
    room -= min(len(checks), room)
    acct = await payments.account(ctx.pool, salon["id"]) if rows else None
    destination = payments.destination_label(acct, lang) if rows else ""
    for row in rows[:room]:
        when = row["starts_at"].astimezone(tz).strftime("%a %d %b %H:%M")
        status_key = {
            "expired": "owner_pending_slot_expired",
            "cancelled": "owner_pending_slot_cancelled",
        }.get(row["booking_status"], "owner_pending_slot_held")
        slot_status = t(lang, status_key)
        body = t(lang, "owner_pending_payment", service=row["service_name"], when=when,
                 client=row["client_name"] or row["client_id"],
                 amount=(row["received_amount"] if row["payment_status"] == "review" and row["received_amount"] is not None
                         else row["amount_kes"]), destination=destination,
                 code=row["mpesa_receipt"] or "?", ref=(row["claim_ref"] or "")[:240], slot_status=slot_status)
        if row["payment_status"] == "review":
            body += "\n" + t(lang, "owner_pending_review", expected=row["expected_amount"] or row["amount_kes"],
                               received=row["received_amount"] if row["received_amount"] is not None else "unclear")
        buttons = [(f"till:yes:{row['payment_id']}", "Ndiyo" if lang == "sw" else "Yes"),
                   (f"till:no:{row['payment_id']}", "Hapana" if lang == "sw" else "No")]
        await outbound.send_buttons(ctx, salon, to, body, buttons)
    if total > OWNER_LIST_PAGE:
        await _say(ctx, salon, to, t(lang, "owner_pending_more", n=total - OWNER_LIST_PAGE))


async def _tell_verified_slot_unavailable(ctx, salon: dict, booking_id: str | None, pay_id: str) -> None:
    if not booking_id:
        return
    row = await ctx.pool.fetchrow(
        "SELECT c.wa_id, c.lang, p.amount_kes FROM bookings b JOIN clients c ON c.id=b.client_id "
        "JOIN payments p ON p.booking_id=b.id WHERE b.id=$1::uuid AND p.id=$2::uuid", booking_id, pay_id)
    if row:
        await outbound.send_text(ctx, salon, row["wa_id"],
                                 t(row["lang"] or "en", "till_verified_slot_unavailable", amount=row["amount_kes"]))


async def _announce_manual(ctx, booking_id: str, pay_id: str) -> None:
    """The owner confirmed the money arrived: reuse the paid announcement path (customer booked,
    owner notified, reminders scheduled, exactly once)."""
    p = await ctx.pool.fetchrow("SELECT * FROM payments WHERE id=$1::uuid", pay_id)
    d = await ctx.pool.fetchrow(payments._DETAIL, booking_id)
    s = payments.Settlement("paid", "", str(p["id"]), booking_id, p["amount_kes"], p["phone"], p["mpesa_receipt"],
                            p["result_code"], settled_via="manual", provider=p["provider"] or "mpesa", **dict(d))
    await payments.announce(ctx, s)


async def _tell_declined(ctx, salon: dict, booking_id: str | None) -> None:
    if not booking_id:
        return
    row = await ctx.pool.fetchrow("SELECT b.status, c.wa_id, c.lang FROM bookings b JOIN clients c ON c.id=b.client_id WHERE b.id=$1::uuid", booking_id)
    if row is None:
        return
    key = "till_declined_closed" if row["status"] in ("cancelled", "expired") else "till_declined"
    await outbound.send_text(ctx, salon, row["wa_id"], t(row["lang"] or "en", key, salon=salon["name"]))


async def _block(ctx, salon, to, rest: str, tz, today: date, lang: str) -> None:
    day = parse_day(rest, today)
    if day is None:
        await _say(ctx, salon, to, t(lang, "owner_ask_day"))
        return
    rng = parse_range(rest)
    if rng is False:
        await _say(ctx, salon, to, t(lang, "owner_bad_range"))
        return
    start = datetime.combine(day, rng[0] if rng else time(0), tz)
    end = datetime.combine(day, rng[1], tz) if rng else datetime.combine(day + timedelta(days=1), time(0), tz)
    await ctx.pool.execute("INSERT INTO time_off (salon_id, starts_at, ends_at, note) VALUES ($1::uuid,$2,$3,'owner')", salon["id"], start, end)
    what = _label(day, today, lang) + (f" {rng[0]:%H:%M}-{rng[1]:%H:%M}" if rng else "")
    rows = await ctx.pool.fetch(
        "SELECT b.id::text, b.starts_at, b.status, sv.name AS service, c.name AS client, c.wa_id AS phone, c.lang, "
        "(SELECT sum(amount_kes) FROM payments p WHERE p.booking_id=b.id AND p.status='paid') AS paid "
        "FROM bookings b JOIN services sv ON sv.id=b.service_id JOIN clients c ON c.id=b.client_id "
        "WHERE b.salon_id=$1::uuid AND b.status IN ('confirmed','held') AND b.starts_at < $3 AND b.ends_at > $2 ORDER BY b.starts_at",
        salon["id"], start, end)
    msg = t(lang, "owner_blocked", what=what)
    if rows:
        rows = [dict(r) for r in rows]
        await _remember_list(ctx, salon, to, rows)
        msg += "\n" + t(lang, "owner_overlap", n=len(rows), lines=_lines(rows, tz, lang))
        for r in rows:
            await outbound.send_text(ctx, salon, r["phone"],
                                     t(r["lang"] or "en", "closed_day", salon=salon["name"], when=what))
        msg += "\n" + t(lang, "owner_block_told", n=len(rows))
    await _say(ctx, salon, to, msg)


async def _unblock(ctx, salon, to, rest: str, tz, today: date, lang: str) -> None:
    day = parse_day(rest, today)
    if day is None:
        await _say(ctx, salon, to, t(lang, "owner_ask_day"))
        return
    start = datetime.combine(day, time(0), tz)
    n = int((await ctx.pool.execute("DELETE FROM time_off WHERE salon_id=$1::uuid AND starts_at < $3 AND ends_at > $2",
                                    salon["id"], start, start + timedelta(days=1))).split()[-1])
    what = _label(day, today, lang)
    await _say(ctx, salon, to, t(lang, "owner_unblocked" if n else "owner_no_blocks", what=what))


async def _deposit(ctx, salon, to, rest: str, lang: str) -> None:
    """Set the booking deposit in KES. Safe without a till: with no till configured the amount is stored and bookings stay free."""
    m = re.fullmatch(r"\d[\d,]*", (rest or "").strip())
    amount = int(m.group(0).replace(",", "")) if m else -1
    if not 0 <= amount <= 100000:
        await _say(ctx, salon, to, t(lang, "owner_deposit_bad"))
        return
    await ctx.pool.execute("UPDATE salons SET deposit_kes=$2 WHERE id=$1::uuid", salon["id"], amount)
    if amount == 0:
        await _say(ctx, salon, to, t(lang, "owner_deposit_off"))
        return
    acct = await payments.account(ctx.pool, salon["id"])
    note = t(lang, "owner_deposit_till", destination=payments.destination_label(acct, lang)) if acct else t(lang, "owner_deposit_notill")
    await _say(ctx, salon, to, t(lang, "owner_deposit_set", amount=amount, note=note))


async def _area(ctx, salon, to, rest: str, lang: str) -> None:
    """Show, set or clear the area that tells this business apart from one with a similar name."""
    from . import names
    from .db import clear_salon_cache
    raw = (rest or "").strip()
    row = await ctx.pool.fetchrow("SELECT name, area FROM salons WHERE id=$1::uuid", salon["id"])
    if not raw:
        await _say(ctx, salon, to, t(lang, "owner_area_show", label=names.display(row["name"], row["area"])))
        return
    if raw.casefold() in _AREA_CLEAR:
        await ctx.pool.execute("UPDATE salons SET area=NULL WHERE id=$1::uuid", salon["id"])
        clear_salon_cache()
        await _say(ctx, salon, to, t(lang, "owner_area_cleared", label=row["name"]))
        return
    area = names.clean_area(raw)
    if area is None:
        await _say(ctx, salon, to, t(lang, "owner_area_bad"))
        return
    await ctx.pool.execute("UPDATE salons SET area=$2 WHERE id=$1::uuid", salon["id"], area)
    clear_salon_cache()
    await _say(ctx, salon, to, t(lang, "owner_area_set", label=names.display(row["name"], area)))


async def _walk_ins_policy(ctx, salon, to: str, rest: str, lang: str) -> None:
    """Read or set the salon's owner-confirmed walk-in policy."""
    from .db import clear_salon_cache
    from .walk_ins import normalize_policy

    choice = re.sub(r"[_-]+", " ", (rest or "").strip().casefold())
    aliases = {
        "welcome": "welcome", "accepted": "welcome", "accept": "welcome",
        "appointments": "appointments_only", "appointment": "appointments_only",
        "appointments only": "appointments_only", "bookings only": "appointments_only",
        "owner": "owner_confirmation", "confirm": "owner_confirmation",
        "check first": "owner_confirmation", "owner confirmation": "owner_confirmation",
        "clear": "unknown", "unknown": "unknown", "unset": "unknown",
        "status": "", "check": "",
    }
    row = await ctx.pool.fetchrow(
        "SELECT walk_in_policy FROM salons WHERE id=$1::uuid", salon["id"])
    current = normalize_policy(row["walk_in_policy"] if row else None)
    if not choice or choice in ("status", "check"):
        await _say(ctx, salon, to, t(lang, "owner_walkins_status",
            policy=t(lang, f"walkins_{current}")))
        return
    policy = aliases.get(choice)
    if policy is None:
        await _say(ctx, salon, to, t(lang, "owner_walkins_bad"))
        return
    await ctx.pool.execute(
        "UPDATE salons SET walk_in_policy=$2,walk_in_policy_updated_at=now(),walk_in_policy_updated_by=$3 "
        "WHERE id=$1::uuid", salon["id"], policy, to,
    )
    clear_salon_cache()
    if policy == "unknown":
        await _say(ctx, salon, to, t(lang, "owner_walkins_cleared"))
    else:
        await _say(ctx, salon, to, t(lang, "owner_walkins_set",
            policy=t(lang, f"walkins_{policy}")))


async def _payment_destination(ctx, salon, to, rest: str, lang: str) -> None:
    """Set an owner-controlled manual deposit destination."""
    parts = (rest or "").strip().split(maxsplit=1)
    if len(parts) != 2:
        await _say(ctx, salon, to, t(lang, "owner_payment_bad"))
        return
    choice, value = parts[0].casefold(), parts[1].strip()
    phone_type = None
    if choice in ("till", "tillnumber"):
        kind = "till"
        destination = value if re.fullmatch(r"\d{7}", value) else None
    else:
        phone_type = {"pochi": "pochi", "send": "send_money", "direct": "send_money",
                      "airtel": "airtel_money"}.get(choice)
        kind = "phone"
        destination = mpesa.normalize_msisdn(value) if phone_type else None
    if not destination:
        await _say(ctx, salon, to, t(lang, "owner_payment_bad"))
        return
    previous = await ctx.pool.fetchrow("SELECT kind, party_b, phone_type FROM salon_payment WHERE salon_id=$1::uuid", salon["id"])
    async with ctx.pool.acquire() as con:
        async with con.transaction():
            await con.execute("UPDATE salon_payment_changes SET status='superseded', resolved_at=now() WHERE salon_id=$1::uuid AND status='pending'", salon["id"])
            change_id = await con.fetchval(
                "INSERT INTO salon_payment_changes (salon_id, requested_by, kind, party_b, phone_type, previous_kind, previous_party_b) "
                "VALUES ($1::uuid,$2,$3,$4,$5,$6,$7) RETURNING id::text",
                salon["id"], to, kind, destination, phone_type, previous["kind"] if previous else None, previous["party_b"] if previous else None)
    old_label = payments.destination_label(dict(previous) | {"manual": True} if previous else None, lang)
    new_label = payments.destination_label({"kind": kind, "party_b": destination, "manual": True, "phone_type": phone_type}, lang)
    buttons = [(f"paydest:yes:{change_id}", t(lang, "owner_payment_btn_yes")[:20]), (f"paydest:no:{change_id}", t(lang, "owner_payment_btn_no")[:20])]
    await outbound.send_buttons(ctx, salon, to, t(lang, "owner_payment_confirm", old=old_label, new=new_label), buttons)


async def _answer_payment_change(ctx, salon: dict, sender: str, answer: str, change_id: str) -> None:
    """The owner's tap on a destination-change request. Applies it only while it is still the pending, unexpired request of this salon."""
    lang = "en"
    async with ctx.pool.acquire() as con:
        async with con.transaction():
            ch = await con.fetchrow(
                "SELECT kind, party_b, phone_type, requested_by, created_at < now() - make_interval(mins => $3) AS late "
                "FROM salon_payment_changes WHERE id=$1::uuid AND salon_id=$2::uuid AND status='pending' FOR UPDATE", change_id, salon["id"], PAYDEST_TTL_MIN)
            if ch is None:
                result = "stale"
            elif ch["late"]:
                await con.execute("UPDATE salon_payment_changes SET status='expired', resolved_at=now() WHERE id=$1::uuid", change_id)
                result = "stale"
            elif answer == "no":
                await con.execute("UPDATE salon_payment_changes SET status='declined', resolved_at=now() WHERE id=$1::uuid", change_id)
                result = "kept"
            else:
                await con.execute(
                    "INSERT INTO salon_payment (salon_id, kind, shortcode, party_b, account_ref, manual, phone_type) "
                    "VALUES ($1::uuid,$2,NULL,$3,'RemboAI',true,$4) "
                    "ON CONFLICT (salon_id) DO UPDATE SET kind=EXCLUDED.kind, shortcode=NULL, party_b=EXCLUDED.party_b, "
                    "account_ref=EXCLUDED.account_ref, manual=true, phone_type=EXCLUDED.phone_type",
                    salon["id"], ch["kind"], ch["party_b"], ch["phone_type"])
                await con.execute("UPDATE salon_payment_changes SET status='applied', resolved_at=now() WHERE id=$1::uuid", change_id)
                result = "applied"
    if result == "applied":
        label = payments.destination_label({"kind": ch["kind"], "party_b": ch["party_b"], "manual": True, "phone_type": ch["phone_type"]}, lang)
        log.info("salon %s changed its deposit destination", salon["id"])
        await _say(ctx, salon, sender, t(lang, "owner_payment_set", destination=label))
    else:
        await _say(ctx, salon, sender, t(lang, "owner_payment_kept" if result == "kept" else "owner_payment_expired"))


async def cancel_booking(ctx, salon: dict, booking_id: str, tz: ZoneInfo) -> dict | None:
    """Cancel a held or confirmed booking of this salon and tell the customer. None if there was nothing to cancel.
    Used by the WhatsApp command and by the web/app API, so both behave identically."""
    row = await ctx.pool.fetchrow(
        "UPDATE bookings b SET status='cancelled' FROM services sv, clients c WHERE b.id=$1::uuid AND b.salon_id=$2::uuid "
        "AND b.status IN ('held','confirmed') AND sv.id=b.service_id AND c.id=b.client_id "
        "RETURNING b.id::text, b.starts_at, sv.name AS service, c.name AS client, c.wa_id AS phone, c.lang, "
        "(SELECT sum(amount_kes) FROM payments p WHERE p.booking_id=b.id AND p.status='paid') AS paid, "
        "(SELECT p.phone FROM payments p WHERE p.booking_id=b.id AND p.status IN ('paid','needs_refund') "
        "ORDER BY p.settled_at DESC NULLS LAST LIMIT 1) AS refund_phone", booking_id, salon["id"])
    if row is None:
        return None
    row = dict(row)
    await payments.park_for_cancellation(ctx.pool, row["id"])
    await cancel_reminders(ctx.pool, row["id"])
    await waitlist.offer_for_booking(ctx, salon, row["id"])
    when = row["starts_at"].astimezone(tz).strftime("%a %d %b, %H:%M")
    cust_refund = t(row["lang"], "cancelled_by_salon_refund", amount=row["paid"]) if row["paid"] else ""
    await _say(ctx, salon, row["phone"], t(row["lang"], "cancelled_by_salon", salon=salon["name"], when=when, refund=cust_refund))
    log.info("owner cancelled a booking for %s", mask(row["phone"]))
    row["when"] = when
    return row


async def _noshow(ctx, salon, to, n: int, tz, lang: str) -> None:
    raw = await ctx.pool.fetchval("SELECT state FROM conversations WHERE salon_id=$1::uuid AND wa_id=$2", salon["id"], to)
    state = raw if isinstance(raw, dict) else __import__("json").loads(raw or "{}")
    ids = state.get("owner_list") or []
    if not 1 <= n <= len(ids):
        await _say(ctx, salon, to, t(lang, "owner_bad_number", n=n))
        return
    bid = ids[n - 1]
    row = await ctx.pool.fetchrow("UPDATE bookings SET status='no_show' WHERE id=$1::uuid AND salon_id=$2::uuid AND status='confirmed' RETURNING id::text, starts_at", bid, salon["id"])
    if row is None:
        held = await ctx.pool.fetchval("SELECT 1 FROM bookings WHERE id=$1::uuid AND status='held'", bid)
        await _say(ctx, salon, to, t(lang, "owner_noshow_held" if held else "owner_bad_number", n=n))
        return
    await ctx.pool.execute("UPDATE reminder_jobs SET status='cancelled' WHERE booking_id=$1::uuid AND status='pending'", bid)
    when = row["starts_at"].astimezone(tz).strftime("%a %d %b, %H:%M")
    await _say(ctx, salon, to, t(lang, "owner_noshow", when=when))
    log.info("owner marked no-show %s", bid)

def _normalize_customer(spec: str) -> str | None:
    """A typed phone number to the wa_id shape the database uses, or None when it is not a number at all."""
    digits = re.sub(r"\D", "", spec or "")
    if digits.startswith("254") and len(digits) == 12:
        return digits
    if len(digits) == 10 and digits.startswith("0"):
        return "254" + digits[1:]
    if len(digits) == 9 and digits[0] in "17":
        return "254" + digits
    return None


async def _customer_bookings(ctx, salon: dict, spec: str, owner: str) -> list[dict] | None:
    """Upcoming bookings for a phone number, or the one entry a bare number points at in the owner's last list.
    None means the spec is neither."""
    if re.fullmatch(r"\d{1,2}", (spec or "").strip()):
        raw = await ctx.pool.fetchval("SELECT state FROM conversations WHERE salon_id=$1::uuid AND wa_id=$2", salon["id"], owner)
        state = raw if isinstance(raw, dict) else json.loads(raw or "{}")
        ids = state.get("owner_list") or []
        n = int(spec)
        if not 1 <= n <= len(ids):
            return []
        rows = await ctx.pool.fetch(
            "SELECT b.id::text, sv.name AS service, b.starts_at, c.name AS client, c.wa_id AS phone "
            "FROM bookings b JOIN services sv ON sv.id=b.service_id JOIN clients c ON c.id=b.client_id "
            "WHERE b.id=$1::uuid AND b.salon_id=$2::uuid AND b.status IN ('held','confirmed')", ids[n - 1], salon["id"])
        return [dict(r) for r in rows]
    phone = _normalize_customer(spec)
    if phone is None:
        return None
    rows = await ctx.pool.fetch(
        "SELECT b.id::text, sv.name AS service, b.starts_at, c.name AS client, c.wa_id AS phone "
        "FROM bookings b JOIN services sv ON sv.id=b.service_id JOIN clients c ON c.id=b.client_id "
        "WHERE b.salon_id=$1::uuid AND c.wa_id=$2 AND b.status IN ('held','confirmed') AND b.starts_at > now() "
        "ORDER BY b.starts_at", salon["id"], phone)
    return [dict(r) for r in rows]


async def _report_cancel(ctx, salon, to, row: dict | None, tz, lang: str, n: int = 0) -> None:
    if row is None:
        await _say(ctx, salon, to, t(lang, "owner_bad_number", n=n))
        return
    refund = t(lang, "owner_refund_hint", amount=row["paid"], phone=display_contact(row.get("refund_phone") or row["phone"])) if row["paid"] else ""
    await _say(ctx, salon, to, t(lang, "owner_cancelled", service=row["service"], when=row["when"], client=row["client"] or "customer", refund=refund))


async def _cancel_who(ctx, salon, to, spec: str, tz, lang: str) -> None:
    rows = await _customer_bookings(ctx, salon, spec, to)
    if rows is None or not rows:
        await _say(ctx, salon, to, t(lang, "owner_cust_none", phone=spec.strip()))
        return
    if len(rows) > 1:
        await _remember_list(ctx, salon, to, rows)
        lines = "\n".join(t(lang, "owner_cust_line", n=i, service=r["service"],
                                          when=r["starts_at"].astimezone(tz).strftime("%a %d %b, %H:%M")) for i, r in enumerate(rows, 1))
        await _say(ctx, salon, to, t(lang, "owner_cust_pick", phone=display_contact(rows[0]["phone"]), lines=lines))
        return
    await _report_cancel(ctx, salon, to, await cancel_booking(ctx, salon, rows[0]["id"], tz), tz, lang)


async def _move_who(ctx, salon, to, spec: str, rest: str, tz, today: date, lang: str) -> None:
    rows = await _customer_bookings(ctx, salon, spec, to)
    if rows is None or not rows:
        await _say(ctx, salon, to, t(lang, "owner_cust_none", phone=spec.strip()))
        return
    if len(rows) > 1:
        await _remember_list(ctx, salon, to, rows)
        lines = "\n".join(t(lang, "owner_cust_line", n=i, service=r["service"],
                                          when=r["starts_at"].astimezone(tz).strftime("%a %d %b, %H:%M")) for i, r in enumerate(rows, 1))
        await _say(ctx, salon, to, t(lang, "owner_cust_pick", phone=display_contact(rows[0]["phone"]), lines=lines))
        return
    day, now = parse_day(rest, today), datetime.now(tz)
    at = parse_time(rest)
    if day is None or at is None or datetime.combine(day, at, tz) <= now:
        await _say(ctx, salon, to, t(lang, "owner_move_usage"))
        return
    from .availability import DAY_KEYS
    try:
        hours = (salon.get("open_hours") or {})[DAY_KEYS[day.weekday()]]
        opens, closes = time.fromisoformat(hours[0]), time.fromisoformat(hours[1])
    except (ValueError, TypeError, IndexError, KeyError):
        hours, opens, closes = None, None, None
    if not hours:
        await _say(ctx, salon, to, t(lang, "owner_move_closed", label=_label(day, today, lang), hours=t(lang, "closed")))
        return
    b = await ctx.pool.fetchrow(
        "SELECT b.staff_id::text AS staff_id, b.service_id::text AS service_id, sv.name AS service, sv.duration_min, "
        "c.wa_id AS phone, c.lang, st.name AS stylist FROM bookings b JOIN services sv ON sv.id=b.service_id "
        "JOIN clients c ON c.id=b.client_id JOIN staff st ON st.id=b.staff_id "
        "WHERE b.id=$1::uuid AND b.status IN ('held','confirmed')", rows[0]["id"])
    if b is None:
        await _say(ctx, salon, to, t(lang, "owner_bad_number", n=0))
        return
    want = datetime.combine(day, at, tz)
    want_end = want + timedelta(minutes=b["duration_min"])
    if at < opens or want_end > datetime.combine(day, closes, tz):
        await _say(ctx, salon, to, t(lang, "owner_move_closed", label=_label(day, today, lang),
                                     hours=f"{opens:%H:%M}-{closes:%H:%M}"))
        return
    own_start = await ctx.pool.fetchval("SELECT starts_at FROM bookings WHERE id=$1::uuid", rows[0]["id"])
    async with ctx.pool.acquire() as con:
        busy = await busy_times(con, [b["staff_id"]], want - timedelta(hours=12), want_end + timedelta(hours=12))
    clash = any(s < want_end and want < e and s != own_start
                for s, e in busy.get(b["staff_id"], []))
    if clash:
        slots = day_slots(day, salon["open_hours"], tz, timedelta(minutes=b["duration_min"]),
                          [{"id": b["staff_id"], "name": b["stylist"]}], busy, want)
        lines = "\n".join(s.starts_at.astimezone(tz).strftime("%H:%M") for s in slots[:3])
        await _say(ctx, salon, to, t(lang, "owner_move_busy", service=b["service"], when=want.strftime("%a %d %b, %H:%M"), lines=lines or "-"))
        return
    try:
        await ctx.pool.execute("UPDATE bookings SET starts_at=$2, ends_at=$3 WHERE id=$1::uuid AND status IN ('held','confirmed')", rows[0]["id"], want, want_end)
    except asyncpg.ExclusionViolationError:
        await _say(ctx, salon, to, t(lang, "owner_move_busy", service=b["service"], when=want.strftime("%a %d %b, %H:%M"), lines="-"))
        return
    await cancel_reminders(ctx.pool, rows[0]["id"])
    try:
        await schedule_reminders(ctx.pool, rows[0]["id"])
    except Exception:
        log.exception("could not reschedule reminders for moved booking %s", rows[0]["id"])
    clang = b["lang"] or "en"
    await outbound.send_text(ctx, salon, b["phone"], t(clang, "moved", salon=salon["name"], service=b["service"],
                                                       when=want.strftime("%a %d %b, %H:%M"), stylist=b["stylist"]))
    await _say(ctx, salon, to, t(lang, "owner_moved", client=display_contact(b["phone"]), service=b["service"],
                                 when=want.strftime("%a %d %b, %H:%M"), stylist=b["stylist"]))
    log.info("owner moved booking %s to %s", rows[0]["id"], want.isoformat())


async def _cancel(ctx, salon, to, n: int, tz, lang: str) -> None:
    raw = await ctx.pool.fetchval("SELECT state FROM conversations WHERE salon_id=$1::uuid AND wa_id=$2", salon["id"], to)
    state = raw if isinstance(raw, dict) else json.loads(raw or "{}")
    ids = state.get("owner_list") or []
    row = await cancel_booking(ctx, salon, ids[n - 1], tz) if 1 <= n <= len(ids) else None
    if row is None:
        await _say(ctx, salon, to, t(lang, "owner_bad_number", n=n))
        return
    refund = t(lang, "owner_refund_hint", amount=row["paid"], phone=display_contact(row.get("refund_phone") or row["phone"])) if row["paid"] else ""
    await _say(ctx, salon, to, t(lang, "owner_cancelled", service=row["service"], when=row["when"], client=row["client"] or "customer", refund=refund))


def _match_staff(name: str, staff: list[dict]) -> list[dict]:
    want = " ".join(name.split()).lower()
    exact = [s for s in staff if s["name"].lower() == want]
    if exact:
        return exact
    starts = [s for s in staff if s["name"].lower().startswith(want)]
    if starts:
        return starts
    return [s for s in staff if want in s["name"].lower()]


async def _late(ctx, salon, to, name: str, minutes: str, tz: ZoneInfo, today: date, lang: str) -> None:
    """Push one stylist's remaining bookings today later, tell each customer with options, and hand the owner the new day schedule."""
    mins = int(minutes)
    if not 1 <= mins <= 480:
        await _say(ctx, salon, to, t(lang, "owner_late_range"))
        return
    staff = [{"id": r["id"], "name": r["name"]} for r in await ctx.pool.fetch(
        "SELECT id::text, name FROM staff WHERE salon_id=$1::uuid AND active ORDER BY name", salon["id"])]
    found = _match_staff(name, staff)
    if not found:
        await _say(ctx, salon, to, t(lang, "owner_late_unknown", name=name.strip()))
        return
    if len(found) > 1:
        await _say(ctx, salon, to, t(lang, "owner_late_ambiguous", names=", ".join(s["name"] for s in found)))
        return
    stylist = found[0]
    start = datetime.combine(today, time(0), tz)
    end = start + timedelta(days=1)
    now = datetime.now(tz)
    async with ctx.pool.acquire() as con, con.transaction():
        fresh = await con.fetchval(
            "INSERT INTO delays (salon_id, staff_id, day, minutes) VALUES ($1::uuid,$2::uuid,$3::date,$4::int) "
            "ON CONFLICT DO NOTHING RETURNING 1", salon["id"], stylist["id"], today, mins)
        moved = []
        if fresh:
            moved = [dict(r) for r in await con.fetch(
                "UPDATE bookings SET starts_at=starts_at + make_interval(mins => $3), ends_at=ends_at + make_interval(mins => $3) "
                "WHERE salon_id=$1::uuid AND staff_id=$2::uuid AND status IN ('held','confirmed') "
                "AND (status='confirmed' OR hold_expires_at > now()) "
                "AND starts_at > $4 AND starts_at >= $5 AND starts_at < $6 "
                "RETURNING id::text, client_id::text, starts_at", salon["id"], stylist["id"], mins, now, start, end)]
            if moved:
                await con.execute(
                    "UPDATE reminder_jobs SET run_at=run_at + make_interval(mins => $2) "
                    "WHERE booking_id = ANY($1::uuid[]) AND status='pending'", [m["id"] for m in moved], mins)
    if fresh and not moved:
        await _say(ctx, salon, to, t(lang, "owner_late_none", stylist=stylist["name"]))
        return
    for m in moved:
        row = await ctx.pool.fetchrow(
            "SELECT sv.name AS service, c.wa_id AS phone, c.lang FROM bookings b "
            "JOIN services sv ON sv.id=b.service_id JOIN clients c ON c.id=b.client_id WHERE b.id=$1::uuid", m["id"])
        when = m["starts_at"].astimezone(tz).strftime("%a %d %b, %H:%M")
        body = t(row["lang"], "late_notice", stylist=stylist["name"], mins=mins, when=when, service=row["service"], salon=salon["name"])
        buttons = [(f"late-keep:{m['id']}", t(row["lang"], "late_btn_keep")[:20]),
                   (f"late-cancel:{m['id']}", t(row["lang"], "late_btn_cancel")[:20]),
                   (f"late-move:{m['id']}", t(row["lang"], "late_btn_move")[:20])]
        await outbound.send_buttons(ctx, salon, row["phone"], body, buttons)
    rows = await _bookings(ctx, salon, today, tz)
    moved_ids = {m["id"] for m in moved if m["starts_at"].astimezone(tz).date() > today}
    if moved_ids:
        next_day_rows = [row for row in await _bookings(ctx, salon, today + timedelta(days=1), tz)
                         if row["id"] in moved_ids]
        if next_day_rows:
            next_label = _label(today + timedelta(days=1), today, lang)
            lines = _lines(rows, tz, lang) if rows else t(lang, "owner_none", label=_label(today, today, lang))
            lines += "\n" + t(lang, "owner_late_next_day", label=next_label,
                               lines=_lines(next_day_rows, tz, lang))
        else:
            lines = _lines(rows, tz, lang) if rows else t(lang, "owner_none", label=_label(today, today, lang))
    else:
        lines = _lines(rows, tz, lang) if rows else t(lang, "owner_none", label=_label(today, today, lang))
    label = _label(today, today, lang)
    await _say(ctx, salon, to, t(lang, "owner_late_done", stylist=stylist["name"], mins=mins, label=label,
                                   lines=lines))
    log.info("owner pushed %s by %d minutes: %d booking(s)", stylist["name"], mins, len(moved))


async def summary_text(ctx, salon: dict, tz: ZoneInfo, now: datetime, lang: str = "en") -> str:
    today = now.date()
    start = datetime.combine(today, time(0), tz)
    money, count = await ctx.pool.fetchrow(
        "SELECT COALESCE(sum(amount_kes),0), count(*) FROM payments WHERE salon_id=$1::uuid AND status='paid' "
        "AND settled_at >= $2 AND settled_at < $3", salon["id"], start, start + timedelta(days=1))
    tomorrow = today + timedelta(days=1)
    rows = await _bookings(ctx, salon, tomorrow, tz)
    label = _label(tomorrow, today, lang)
    body = t(lang, "owner_day", label=label, lines=_lines(rows, tz, lang)) if rows else t(lang, "owner_none", label=label)
    return t(lang, "owner_summary", today=today.strftime("%a %d %b"), money=money, count=count, tomorrow=body)


async def daily_summaries(ctx) -> int:
    """Once per local day, after SUMMARY_HOUR, send each owner tomorrow's bookings and today's deposits.
    WhatsApp only delivers free text within 24 hours of the owner's last message, so a delivery failure is logged, not fatal."""
    sent = 0
    for salon in await ctx.pool.fetch(
            "SELECT id::text, " + LABEL + " AS name, wa_phone_number_id, timezone, owner_wa_id FROM salons WHERE active AND owner_wa_id IS NOT NULL"):
        salon = dict(salon)
        tz = ZoneInfo(salon["timezone"])
        now = datetime.now(tz)
        if now.hour < SUMMARY_HOUR:
            continue
        claimed = await ctx.pool.fetchval(
            "UPDATE salons SET last_summary_on=$2 WHERE id=$1::uuid AND (last_summary_on IS NULL OR last_summary_on < $2) RETURNING 1",
            salon["id"], now.date())
        if claimed:
            await _say(ctx, salon, salon["owner_wa_id"], await summary_text(ctx, salon, tz, now))
            sent += 1
    return sent
