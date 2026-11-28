"""Telegram owner commands for pairing and revoking Glance devices."""
from __future__ import annotations

import re
import unicodedata

from . import glance_sessions


PAIR_COMMAND = re.compile(r"^\s*/?glance\s+pair\s*$", re.I)
DEVICES_COMMAND = re.compile(r"^\s*/?glance\s+devices\s*$", re.I)
PAIR_CALLBACK = re.compile(r"^glance:pair:([0-9a-fA-F-]{36})$")
REVOKE_CALLBACK = re.compile(r"^glance:revoke:([0-9a-fA-F-]{36})$")
PAIR_ACTION = re.compile(r"\b(?:pair(?:ed|ing)?|connect|link|set[ -]?up)\b", re.I)
PAIR_DEVICE = re.compile(r"\b(?:remboai\s+glance|glance|g2|glasses|even\s+realities)\b", re.I)
PAIR_REQUEST = re.compile(
    r"\b(?:can you|can i|could you|could i|would you|please|i want|i need|i would like|i'd like|"
    r"i'm trying to|im trying to|help me|let's|lets|start|pair|connect|link|set up|setup)\b",
    re.I,
)
PAIR_INFORMATION_QUESTION = re.compile(r"\b(?:how|what|why|where|when|explain|tell me about)\b", re.I)
PAIR_YES = {"yes"}
PAIR_NO = {"no"}


def is_command(text: str) -> bool:
    return bool(PAIR_COMMAND.fullmatch(text or "") or DEVICES_COMMAND.fullmatch(text or ""))


def is_conversational_pairing_request(text: str) -> bool:
    """Recognize a clear plain-language request, leaving questions for the AI to clarify."""
    value = (text or "").strip()
    return bool(value and PAIR_ACTION.search(value) and PAIR_DEVICE.search(value)
                and PAIR_REQUEST.search(value) and not PAIR_INFORMATION_QUESTION.search(value))


def is_pairing_request(text: str) -> bool:
    return bool(PAIR_COMMAND.fullmatch(text or "") or is_conversational_pairing_request(text))


def _clean_label(value: str | None, limit: int = 32) -> str:
    text = unicodedata.normalize("NFC", str(value or ""))
    text = "".join(ch for ch in text if unicodedata.category(ch) not in {"Cc", "Cf", "Cs", "Co", "Cn"})
    return " ".join(text.split())[:limit] or "Salon"


def _bot_id(ctx, salon: dict) -> str | None:
    sender = getattr(ctx.wa, "tg", None)
    bot_key = getattr(sender, "bot_key", None)
    configured = salon.get("tg_bot_id")
    if not bot_key or not configured or configured != bot_key:
        return None
    return bot_key


async def _send(ctx, sender: str, body: str, buttons: list[tuple[str, str]] | None = None) -> bool:
    # Intentionally bypass outbound conversational tracing when returning a pairing code.
    # Pairing codes must never be written to conversation_trace_replies or outbound logs.
    if not sender.startswith("tg:"):
        return False
    if buttons:
        return await ctx.wa.send_buttons(None, "", sender, body, buttons)
    return await ctx.wa.send_text(None, "", sender, body)


async def _send_pairing_code(ctx, salon: dict, sender: str, bot_id: str,
                            *, confirmation_id: str) -> bool:
    try:
        issued = await glance_sessions.issue_pairing_code(
            ctx.pool, ctx.settings, sender, salon["id"], bot_id,
            confirmation_id=confirmation_id)
    except glance_sessions.GlanceAuthError as exc:
        await _send(ctx, sender, exc.message)
        return True
    salon_name = _clean_label(issued["salon_name"])
    body = (f"RemboAI Glance pairing for {salon_name}\n\n"
            f"Code: {issued['code']}\nExpires in 5 minutes. Enter it in the Glance phone app.")
    # Do not log the body or route this through the conversational trace helpers.
    await _send(ctx, sender, body)
    return True


def _normalized_words(value: str) -> str:
    text = unicodedata.normalize("NFKD", value or "").casefold()
    text = "".join(char for char in text if not unicodedata.category(char).startswith("M"))
    return " ".join(re.sub(r"[^\w]+", " ", text).split())


def _match_owner_salon(salons: list[dict], phrase: str) -> dict | None:
    """Match a salon name or slug only when one most-specific owner-owned result exists."""
    text = f" {_normalized_words(phrase)} "
    matches: dict[str, tuple[int, dict]] = {}
    for salon in salons:
        labels = {str(salon.get("name") or ""), str(salon.get("slug") or "").replace("-", " ")}
        normalized_labels = [_normalized_words(label) for label in labels]
        lengths = [len(label) for label in normalized_labels
                   if label and f" {label} " in text]
        if lengths:
            matches[salon["id"]] = (max(lengths), salon)
    if not matches:
        return None
    longest = max(length for length, _ in matches.values())
    best = [salon for length, salon in matches.values() if length == longest]
    return best[0] if len(best) == 1 else None


def _salon_choice_prompt(salons: list[dict], not_matched: bool = False) -> str:
    names = [_clean_label(row.get("name")) for row in salons[:6]]
    suffix = ", and others" if len(salons) > len(names) else ""
    lead = "I couldn't match that business. " if not_matched else ""
    return (f"{lead}Which business should I pair Glance with? Reply with its name: "
            f"{', '.join(names)}{suffix}.")


async def handle_pairing_request(ctx, sender: str, bot_id: str, text: str,
                                 *, salon_hint_id: str | None = None,
                                 salon_selector: str | None = None) -> bool:
    """Start pairing from the current owner/bot context, asking for a name if ambiguous."""
    if not (PAIR_COMMAND.fullmatch(text or "") or is_conversational_pairing_request(text)):
        return False
    tg = getattr(ctx.wa, "tg", None)
    if (not sender.startswith("tg:") or not bot_id
            or getattr(tg, "bot_key", None) != bot_id):
        return False
    salons = await glance_sessions.eligible_owner_salons(ctx.pool, sender, bot_id)
    if not salons:
        return False

    target = next((row for row in salons if row["id"] == salon_hint_id), None) if salon_hint_id else None
    if salon_hint_id and target is None:
        await _send(ctx, sender, "I couldn't verify that salon for your Glance pairing request.")
        return True
    if target is None and salon_selector:
        target = _match_owner_salon(salons, salon_selector)
        if target is None:
            await _send(ctx, sender,
                        "I couldn't find that business for Glance pairing. Check the business name and try again.")
            return True
    if target is None and not salon_selector:
        target = _match_owner_salon(salons, text)
    if target is None and len(salons) == 1:
        target = salons[0]

    try:
        await glance_sessions.create_pairing_confirmation(
            ctx.pool, ctx.settings, sender, bot_id, target["id"] if target else None)
    except glance_sessions.GlanceAuthError as exc:
        await _send(ctx, sender, exc.message)
        return True
    body = (_salon_choice_prompt(salons) if target is None else
            f"I can pair RemboAI Glance with {_clean_label(target['name'])}. "
            "Reply yes to create the code or no to cancel.")
    await _send(ctx, sender, body)
    return True


async def handle_pairing_reply(ctx, sender: str, bot_id: str, text: str,
                               *, salon_selector: str | None = None) -> bool:
    """Resolve a pending salon choice or yes/no against its saved owner/bot intent."""
    tg = getattr(ctx.wa, "tg", None)
    if (not sender.startswith("tg:") or not bot_id
            or getattr(tg, "bot_key", None) != bot_id):
        return False
    # A fresh pairing request replaces the previous prompt and starts over.
    if is_pairing_request(text):
        return False
    try:
        pending = await glance_sessions.pending_pairing_confirmation(ctx.pool, ctx.settings, sender, bot_id)
    except glance_sessions.GlanceAuthError:
        return False
    if pending is None:
        return False

    answer = _normalized_words(text.strip().strip(".!? "))
    salons = await glance_sessions.eligible_owner_salons(ctx.pool, sender, bot_id)
    if salon_selector:
        routed_salon = _match_owner_salon(salons, salon_selector)
        if routed_salon is None:
            await _send(ctx, sender, "I couldn't match that business to an active salon you own on this bot.")
            return True
        if pending["salon_id"] and routed_salon["id"] != pending["salon_id"]:
            await _send(ctx, sender,
                        f"The pending Glance confirmation is for {_clean_label(pending['salon_name'])}. "
                        "Reply yes or no to that request, or ask me to start a new one.")
            return True
    if answer in PAIR_NO:
        await glance_sessions.cancel_pairing_confirmation(ctx.pool, ctx.settings, sender, bot_id)
        await _send(ctx, sender, "Okay, I cancelled the Glance pairing request. No code was created.")
        return True

    if pending["salon_id"] is None:
        if not salons:
            await glance_sessions.cancel_pairing_confirmation(ctx.pool, ctx.settings, sender, bot_id)
            await _send(ctx, sender, "No active salon is available for Glance pairing on this bot.")
            return True
        if answer in PAIR_YES:
            await _send(ctx, sender, _salon_choice_prompt(salons))
            return True
        target = _match_owner_salon(salons, salon_selector or text)
        if target is None:
            await _send(ctx, sender, _salon_choice_prompt(salons, not_matched=True))
            return True
        selected = await glance_sessions.select_pending_pairing_salon(
            ctx.pool, ctx.settings, sender, bot_id, target["id"])
        if selected is None:
            await _send(ctx, sender, "That pairing request expired. Ask me to pair Glance again.")
            return True
        await _send(ctx, sender,
                    f"I can pair RemboAI Glance with {_clean_label(selected['salon_name'])}. "
                    "Reply yes to create the code or no to cancel.")
        return True

    if answer in PAIR_YES:
        await _send_pairing_code(ctx, {"id": pending["salon_id"]}, sender, bot_id,
                                 confirmation_id=pending["id"])
        return True

    # An unrelated message ends the short confirmation window before normal owner routing.
    await glance_sessions.cancel_pairing_confirmation(ctx.pool, ctx.settings, sender, bot_id)
    return False


async def handle_conversational_pairing_request(ctx, salon: dict, sender: str, text: str) -> bool:
    """Compatibility entry point for owner flows which already resolved a salon."""
    bot_id = _bot_id(ctx, salon)
    if bot_id is None:
        return False
    return await handle_pairing_request(ctx, sender, bot_id, text, salon_hint_id=salon["id"])


async def handle_command(ctx, salon: dict, sender: str, text: str) -> bool:
    if not is_command(text):
        return False
    if not sender.startswith("tg:") or (salon.get("owner_wa_id") or "") != sender:
        return False
    bot_id = _bot_id(ctx, salon)
    if bot_id is None:
        await _send(ctx, sender, "Use the authenticated RemboAI Telegram owner chat to manage Glance.")
        return True
    if PAIR_COMMAND.fullmatch(text or ""):
        # Keep the old command as an alias, but use the same current-salon,
        # plain-text confirmation flow as a natural-language pairing request.
        return await handle_conversational_pairing_request(ctx, salon, sender, "Please pair Glance")
    sessions = await glance_sessions.list_owner_sessions(ctx.pool, sender, bot_id)
    if not sessions:
        await _send(ctx, sender, "No active Glance devices are paired.")
        return True
    buttons = []
    lines = ["Active Glance devices:"]
    for row in sessions[:90]:
        device = _clean_label(row["device_label"], 24)
        salon_label = _clean_label(row["salon_name"], 24)
        created = row["created_at"].strftime("%d %b %H:%M UTC")
        lines.append(f"{device} · {salon_label} · paired {created}")
        buttons.append((f"glance:revoke:{row['session_id']}", f"Revoke {device}"[:32]))
    await _send(ctx, sender, "\n".join(lines), buttons)
    return True


async def handle_tap(ctx, salon: dict, sender: str, callback_data: str) -> bool:
    if not sender.startswith("tg:") or (salon.get("owner_wa_id") or "") != sender:
        return False
    bot_id = _bot_id(ctx, salon)
    if bot_id is None:
        return False
    if PAIR_CALLBACK.fullmatch(callback_data or ""):
        await _send(ctx, sender,
                    "Pairing now uses this salon's Telegram chat. Ask me to pair Glance, then reply yes or no.")
        return True
    if match := REVOKE_CALLBACK.fullmatch(callback_data or ""):
        result = await glance_sessions.revoke_owner_session(ctx.pool, sender, bot_id, match[1])
        if result is None:
            await _send(ctx, sender, "That device is unavailable or is no longer yours to revoke.")
        else:
            await _send(ctx, sender, f"Revoked { _clean_label(result['device_label'], 24) } for { _clean_label(result['salon_name'], 24) }.")
        return True
    return False
