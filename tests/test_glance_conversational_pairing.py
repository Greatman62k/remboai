import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app import owner
from app.channels.whatsapp import Message
from app.conversation import handle as handle_message
from app.glance_sessions import pairing_digest
from app.main import app
from tests.test_glance_day1 import HMAC_KEY, OWNER, _built, needs_db


async def _salon(pool, salon_id):
    return dict(await pool.fetchrow(
        "SELECT id::text,name,owner_wa_id,tg_bot_id FROM salons WHERE id=$1::uuid", salon_id))


async def _request_pairing(ctx, salon):
    return await owner.handle(
        ctx, salon, OWNER, "Could you connect my Even Realities G2 to RemboAI Glance?",
        ZoneInfo("UTC"), datetime.now(timezone.utc))


@needs_db
@pytest.mark.asyncio
async def test_natural_pairing_uses_current_salon_and_plain_yes_issues_one_code(caplog):
    pool, outside, salon_id, _ = await _built()
    try:
        salon = await _salon(pool, salon_id)
        ctx = app.state.ctx
        assert await _request_pairing(ctx, salon)

        prompt = outside.tg[-1]
        assert "Reply yes to create the code or no to cancel" in prompt["text"]
        assert salon["name"] in prompt["text"]
        assert "reply_markup" not in prompt
        assert await pool.fetchval("SELECT count(*) FROM glance_pairing_codes") == 0
        intent = await pool.fetchrow(
            "SELECT salon_id::text,consumed_at,cancelled_at FROM glance_pairing_confirmations")
        assert intent["salon_id"] == salon_id
        assert intent["consumed_at"] is None and intent["cancelled_at"] is None

        assert await owner.handle_glance_pairing_reply(ctx, OWNER, "tg:111", "yes")
        code_message = outside.tg[-1]["text"]
        code = re.search(r"Code: ([0-9A-HJKMNP-TV-Z]{12})", code_message).group(1)
        assert "reply_markup" not in outside.tg[-1]
        assert await pool.fetchval(
            "SELECT count(*) FROM glance_pairing_codes WHERE salon_id=$1::uuid", salon_id) == 1
        stored = await pool.fetchrow(
            "SELECT code_digest,key_version FROM glance_pairing_codes WHERE salon_id=$1::uuid", salon_id)
        assert bytes(stored["code_digest"]) == pairing_digest(code, bytes.fromhex(HMAC_KEY))
        assert code.encode() not in bytes(stored["code_digest"])
        assert await pool.fetchval(
            "SELECT consumed_at IS NOT NULL FROM glance_pairing_confirmations WHERE salon_id=$1::uuid", salon_id)
        assert code not in caplog.text

        # A repeated yes has no active confirmation and cannot issue a second code.
        assert not await owner.handle_glance_pairing_reply(ctx, OWNER, "tg:111", "yes")
        assert await pool.fetchval("SELECT count(*) FROM glance_pairing_codes") == 1
    finally:
        await pool.close()


@needs_db
@pytest.mark.asyncio
async def test_plain_no_cancels_without_issuing_a_code():
    pool, outside, salon_id, _ = await _built()
    try:
        salon = await _salon(pool, salon_id)
        ctx = app.state.ctx
        assert await _request_pairing(ctx, salon)
        assert await owner.handle_glance_pairing_reply(ctx, OWNER, "tg:111", "no")
        assert "No code was created" in outside.tg[-1]["text"]
        assert await pool.fetchval("SELECT count(*) FROM glance_pairing_codes") == 0
        assert await pool.fetchval(
            "SELECT cancelled_at IS NOT NULL FROM glance_pairing_confirmations WHERE salon_id=$1::uuid",
            salon_id)
    finally:
        await pool.close()


@needs_db
@pytest.mark.asyncio
async def test_shared_bot_asks_for_salon_name_and_plain_yes_uses_saved_salon_before_default_routing():
    pool, outside, salon_id, _ = await _built()
    try:
        other_id = await pool.fetchval(
            "INSERT INTO salons (name,wa_phone_number_id,tg_bot_id,owner_wa_id) "
            "VALUES ('Second Shop','PAIR-SECOND','tg:111',$1) RETURNING id::text", OWNER)
        ctx = app.state.ctx
        await handle_message(ctx, Message("tg:801", OWNER, "Owner", "tg:111", "text", "Could you pair Glance?"))
        assert "Which business should I pair Glance with?" in outside.tg[-1]["text"]
        assert "Zuri Cuts" in outside.tg[-1]["text"] and "Second Shop" in outside.tg[-1]["text"]
        assert await pool.fetchval("SELECT count(*) FROM glance_pairing_codes") == 0

        await handle_message(ctx, Message("tg:802", OWNER, "Owner", "tg:111", "text", "Second Shop"))
        assert "Second Shop" in outside.tg[-1]["text"]
        assert "Reply yes to create the code or no to cancel" in outside.tg[-1]["text"]
        assert await pool.fetchval("SELECT count(*) FROM glance_pairing_codes") == 0

        # The plain yes is processed from the saved owner/bot intent before the default salon resolver.
        await handle_message(ctx, Message("tg:803", OWNER, "Owner", "tg:111", "text", "yes"))
        code = re.search(r"Code: ([0-9A-HJKMNP-TV-Z]{12})", outside.tg[-1]["text"]).group(1)
        assert await pool.fetchval(
            "SELECT 1 FROM glance_pairing_codes WHERE salon_id=$1::uuid AND code_digest=$2",
            other_id, pairing_digest(code, bytes.fromhex(HMAC_KEY)))
        assert not await pool.fetchval(
            "SELECT EXISTS(SELECT 1 FROM glance_pairing_codes WHERE salon_id=$1::uuid)", salon_id)
    finally:
        await pool.close()


@needs_db
@pytest.mark.asyncio
async def test_explicit_owner_route_cannot_confirm_a_different_pending_salon():
    pool, outside, salon_id, _ = await _built()
    try:
        await pool.execute("UPDATE salons SET slug='zuri-cuts' WHERE id=$1::uuid", salon_id)
        other_id = await pool.fetchval(
            "INSERT INTO salons (name,slug,wa_phone_number_id,tg_bot_id,owner_wa_id) "
            "VALUES ('Second Shop','second-shop','PAIR-SECOND','tg:111',$1) RETURNING id::text", OWNER)
        ctx = app.state.ctx

        await handle_message(ctx, Message(
            "tg:811", OWNER, "Owner", "tg:111", "text", "/owner second-shop | Could you pair Glance?"))
        assert "Second Shop" in outside.tg[-1]["text"]
        assert await pool.fetchval("SELECT count(*) FROM glance_pairing_codes") == 0

        await handle_message(ctx, Message("tg:812", OWNER, "Owner", "tg:111", "text", "/owner zuri-cuts | yes"))
        assert "pending Glance confirmation is for Second Shop" in outside.tg[-1]["text"]
        assert await pool.fetchval("SELECT count(*) FROM glance_pairing_codes") == 0

        await handle_message(ctx, Message("tg:813", OWNER, "Owner", "tg:111", "text", "yes"))
        code = re.search(r"Code: ([0-9A-HJKMNP-TV-Z]{12})", outside.tg[-1]["text"]).group(1)
        assert await pool.fetchval(
            "SELECT 1 FROM glance_pairing_codes WHERE salon_id=$1::uuid AND code_digest=$2",
            other_id, pairing_digest(code, bytes.fromhex(HMAC_KEY)))
    finally:
        await pool.close()


@needs_db
@pytest.mark.asyncio
async def test_non_owner_and_expired_prompt_cannot_issue_code():
    pool, _, salon_id, _ = await _built()
    try:
        salon = await _salon(pool, salon_id)
        ctx = app.state.ctx
        assert not await owner.handle(ctx, salon, "tg:799999999",
                                      "Please pair my G2 with Glance.",
                                      ZoneInfo("UTC"), datetime.now(timezone.utc))
        assert await pool.fetchval("SELECT count(*) FROM glance_pairing_confirmations") == 0

        assert await _request_pairing(ctx, salon)
        await pool.execute(
            "UPDATE glance_pairing_confirmations SET created_at=now()-interval '6 minutes', "
            "expires_at=now()-interval '1 second' WHERE salon_id=$1::uuid", salon_id)
        assert not await owner.handle_glance_pairing_reply(ctx, OWNER, "tg:111", "yes")
        assert await pool.fetchval("SELECT count(*) FROM glance_pairing_codes") == 0
    finally:
        await pool.close()


def test_pairing_language_recognizes_requests_but_not_information_questions():
    from app.glance_owner import is_conversational_pairing_request

    assert is_conversational_pairing_request("Pair my G2 with Glance")
    assert is_conversational_pairing_request("Could you connect my glasses to Glance?")
    assert is_conversational_pairing_request("Can I pair Glance with my G2?")
    assert not is_conversational_pairing_request("How do I pair Glance?")
    assert not is_conversational_pairing_request("My glasses are paired with Glance")
    assert owner.is_command("Could you connect my G2 to Glance?")
    assert not owner.is_command("How do I pair Glance?")
