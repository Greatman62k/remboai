import pytest

from app.walk_ins import classify_question, customer_reply, normalize_policy, prompt_fact


@pytest.mark.parametrize(("text", "intent"), [
    ("Do you accept walk-ins?", "policy"),
    ("Are walk-ins accepted this afternoon?", "availability"),
    ("Can I come without an appointment tomorrow?", "availability"),
    ("Je, mnapokea walk-ins leo?", "availability"),
    ("Mnakubali wateja bila miadi?", "policy"),
])
def test_walk_in_question_intent_distinguishes_policy_from_live_availability(text, intent):
    assert classify_question(text) == intent


@pytest.mark.parametrize("text", [
    "Do you offer appointments?",
    "I have a walk-in appointment next week.",
    "What is the price of a haircut?",
])
def test_unrelated_or_non_question_text_is_not_classified_as_walk_in_question(text):
    assert classify_question(text) is None


def test_walk_in_policy_answers_are_bounded_and_never_claim_live_capacity():
    assert customer_reply("welcome", "en") == (
        "Yes. Walk-ins are generally welcome, subject to current availability. "
        "This does not confirm a place or wait time."
    )
    assert customer_reply("appointments_only", "en") == (
        "This business takes appointments only. I can help check an available appointment."
    )
    assert customer_reply("owner_confirmation", "en") is None
    assert customer_reply("unknown", "en") is None


def test_walk_in_policy_normalizes_invalid_values_to_unknown_for_the_model():
    assert normalize_policy(" WELCOME ") == "welcome"
    assert normalize_policy("unsupported") == "unknown"
    assert prompt_fact("unsupported") == "Not configured. Do not infer a policy; ask the owner through hand_to_owner."
