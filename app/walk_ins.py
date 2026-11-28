"""Owner-confirmed walk-in policy and customer question classification."""
from __future__ import annotations

import re


POLICIES = {"unknown", "welcome", "appointments_only", "owner_confirmation"}
_WALK_IN = re.compile(
    r"\b(?:walk[\s-]*ins?|drop[\s-]*ins?|without\s+(?:an?\s+)?appointment|no\s+appointment|"
    r"bila\s+miadi|kuja\s+bila\s+miadi|kuja\s+moja\s+kwa\s+moja)\b",
    re.I,
)
_QUESTION = re.compile(
    r"\?|\b(?:do\s+you|does\s+(?:the\s+)?(?:salon|shop|business)|are\s+you|can\s+i|could\s+i|"
    r"may\s+i|will\s+you|would\s+you|accept(?:s|ed|ing)?|take|takes|taking|allow(?:s|ed)?|"
    r"welcome|mnakubali|mnapokea|mna(?:pokea|kubali)|naweza|inawezekana|je)\b",
    re.I,
)
_CURRENT_AVAILABILITY = re.compile(
    r"\b(?:today|tonight|now|right\s+now|this\s+(?:morning|afternoon|evening)|after\s+lunch|"
    r"tomorrow|available|availability|space|fit\s+me|free|at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?|"
    r"(?:by|after|before|until|till)\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?|"
    r"leo|sasa|mchana|jioni|asubuhi|kesho|nafasi)\b",
    re.I,
)


def normalize_policy(value: object) -> str:
    policy = str(value or "unknown").strip().lower()
    return policy if policy in POLICIES else "unknown"


def classify_question(text: str | None) -> str | None:
    """Return ``policy`` or ``availability`` for walk-in questions, else None.

    A time-specific or capacity question is always treated as live availability;
    appointment slots do not establish walk-in capacity.
    """
    value = text or ""
    if not _WALK_IN.search(value):
        return None
    if not (_QUESTION.search(value) or _CURRENT_AVAILABILITY.search(value)):
        return None
    return "availability" if _CURRENT_AVAILABILITY.search(value) else "policy"


def customer_reply(policy: str, lang: str) -> str | None:
    policy = normalize_policy(policy)
    if policy == "welcome":
        return (
            "Yes. Walk-ins are generally welcome, subject to current availability. "
            "This does not confirm a place or wait time."
            if lang != "sw" else
            "Ndiyo. Kwa kawaida, wanaokuja bila miadi wanakaribishwa kutegemea nafasi. "
            "Hii haithibitishi kuwa nafasi ipo au muda wa kusubiri."
        )
    if policy == "appointments_only":
        return (
            "This business takes appointments only. I can help check an available appointment."
            if lang != "sw" else
            "Biashara hii inapokea miadi iliyowekwa pekee. Naweza kusaidia kuangalia muda unaopatikana."
        )
    return None


def prompt_fact(value: object) -> str:
    return {
        "welcome": "Walk-ins are generally welcome, subject to current availability; this is not a live capacity guarantee.",
        "appointments_only": "Appointments only; do not say walk-ins are accepted.",
        "owner_confirmation": "Owner confirmation is required before answering walk-in questions.",
        "unknown": "Not configured. Do not infer a policy; ask the owner through hand_to_owner.",
    }[normalize_policy(value)]
