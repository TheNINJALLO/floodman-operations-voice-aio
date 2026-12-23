"""Coverage, ordinary spoken service questions, and call-safe recovery."""
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from app.company_conversation import safe_answer
from app.grok_account import GrokAccountLLM
from app.knowledge import KnowledgeBase
from app.prepared_answers import PreparedAnswers
from app.streaming_stt import needs_conversation_recovery
from test_conversation import core


@pytest.mark.asyncio
async def test_misheard_service_then_area_then_water_report(core):
    core.llm.answer = AsyncMock(side_effect=AssertionError("No model needed"))
    session = core.create_session("spoken-water")
    unclear = await core.process(session, "Do you guys do efforts?")
    assert "missed" in unclear.text and unclear.text.count("?") == 1
    assert "estimate" not in unclear.text and session.state.stage == "issue"
    area = await core.process(session, "Do you guys service Northern Michigan?")
    assert "Yes" in area.text and "Northern Michigan" in area.text
    assert not session.state.description and not session.state.address
    reply = await core.process(session, "Oh you got to take care of water that's coming into a house")
    assert "remove the water" in reply.text and "still coming in" in reply.text
    assert reply.speech_parts[-1].endswith("?") and session.state.stage == "water_condition"
    assert not core.notifier.sent
    urgent = await core.process(session, "It's still rising")
    assert session.state.urgency == "emergency" and core.notifier.sent
    assert urgent.transfer_number == core.settings.emergency_transfer_number


@pytest.mark.asyncio
@pytest.mark.parametrize("town", ["Traverse City", "What about Traverse City?", "I live in Traverse City, Michigan"])
async def test_town_after_region_is_a_lookup_only(core, town):
    session = core.create_session("town")
    await core.process(session, "What areas do you guys cover")
    reply = await core.process(session, town)
    assert "Traverse City" in reply.text and "published service area" in reply.text
    assert session.state.stage == "issue" and not session.state.description
    assert not session.state.address and not session.state.service_area_city
    assert (await core.process(session, "Say that again")).text == reply.text
    assert not core.notifier.sent


@pytest.mark.asyncio
async def test_city_uses_live_list_and_only_exact_place(core):
    session = core.create_session("city")
    core.business.cities = {"grand rapids"}
    for town in ("Traverse City", "East Grand Rapids", "Grand Rapids Ohio"):
        reply = await core.process(session, f"Do you guys service {town}?")
        assert "check whether" in reply.text and "Yes" not in reply.text
    reply = await core.process(session, "Do you work in Grand Rapids, MI?")
    assert "Yes, Grand Rapids" in reply.text
    assert "service list" not in (await core.process(session, "Do you service sump pumps?")).text


@pytest.mark.asyncio
async def test_unlisted_town_after_invitation_is_not_intake_or_a_promise(core):
    session = core.create_session("unlisted")
    await core.process(session, "Do you guys service Northern Michigan?")
    reply = await core.process(session, "Detroit")
    assert "repeat the town" in reply.text and session.state.stage == "issue"
    reply = await core.process(session, "Detroit, Michigan")
    assert "check whether" in reply.text and session.state.stage == "issue"
    assert not session.state.description and not session.state.address
    await core.process(session, "Do you serve West Michigan?")
    assert (await core.process(session, "That's all")).end_call


@pytest.mark.asyncio
async def test_telephone_recognition_variants_and_unclear_town(core):
    session = core.create_session("noisy-audio")
    assert "Yes, we serve" in (await core.process(session, "DO YOU GUY SERVICE NORTHERN MICHIGAN")).text
    reply = await core.process(session, "TVER")
    assert "repeat the town" in reply.text and "Traverse" not in reply.text
    assert "Yes, Traverse City" in (await core.process(session, "TRAVERS CITY MICHIGAN")).text
    assert "basements" in (await core.process(session, "WHAT DO YOU GODS DO")).text
    assert "basements" in (await core.process(session, "WHAT ARE YOU GODS DO")).text
    core.business.cities.discard("traverse city")
    assert "Yes" not in (await core.process(session, "Do you service Travers City?")).text
    assert core.business.service_area("Travers City").status == "manual_confirmation"
    assert not session.state.description and not session.state.address and session.state.stage == "issue"


@pytest.mark.asyncio
async def test_plain_language_problems_change_topics_even_if_model_down(core):
    session = core.create_session("problem-wording")
    assert "digital assistant" in (await core.process(session, "Who am I talking to?")).text
    await core.process(session, "What about crawl spaces?")
    reply = await core.process(session, "What can you do for a basement that leaks every time it rains?")
    assert "gutters" in reply.text and "crawl" not in reply.text
    reply = await core.process(session, "What about a crack in the foundation?")
    assert "shifted" in reply.text and session.state.stage == "issue"


@pytest.mark.asyncio
async def test_area_answer_does_not_swallow_pending_contact(core):
    session = core.create_session("contact-town")
    session.state.stage = "name"
    core.business.cities = {"sam jones"}
    await core.process(session, "Do you serve Northern Michigan?")
    await core.process(session, "Sam Jones")
    assert session.state.stage == "confirm_name" and session.state.name == "Sam Jones"


@pytest.mark.asyncio
@pytest.mark.parametrize("question,detail", [
    ("Could you tell me about water damage restoration?", "dehumidifiers"),
    ("How about water proofing", "grading"),
    ("Do you guys handle foundation repairs too", "shifted"),
    ("Tell me more about crawlspace encapsulation", "vapor barrier"),
    ("What about mould removal", "HEPA"),
    ("Can you tell me about sump pumps", "drains"),
])
async def test_natural_service_phrasing_and_short_followup(core, question, detail):
    core.llm.answer = AsyncMock(side_effect=AssertionError("No model needed"))
    session = core.create_session("work")
    session.state.stage = "email"
    reply = await core.process(session, question)
    assert detail in reply.text
    follow_up = await core.process(session, "What's involved?")
    assert detail in follow_up.text and session.state.stage == "email" and not session.state.email
    assert not core.notifier.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("question", [
    "Can you tell me what you guys do?", "I was wondering what kind of work you do",
    "What exactly do you do?", "Could you tell me what services you provide?",
])
async def test_indirect_company_overviews_include_real_services(core, question):
    session = core.create_session("indirect")
    reply = await core.process(session, question)
    assert "basements" in reply.text and "mold" in reply.text and "sump pumps" in reply.text
    assert "free inspections" in (await core.process(session, "How much do you charge to do an inspection?")).text
    assert session.state.stage == "issue"


@pytest.mark.asyncio
async def test_more_adds_approved_detail_but_repeat_replays_the_last_answer(core):
    session = core.create_session("more")
    assert "basements" in (await core.process(session, "What do you guys do?")).text
    assert "fifty years" in (await core.process(session, "Tell me more")).text
    first = await core.process(session, "How do you dry out a wet basement?")
    second = await core.process(session, "Can you tell me more?")
    assert "dehumidifiers" in first.text and "measure" in second.text
    assert first.text != second.text
    assert (await core.process(session, "Say that again")).text == second.text
    assert not core.notifier.sent


@pytest.mark.asyncio
async def test_timeout_recovers_relevant_process_and_respects_approval(core):
    session = core.create_session("timeout")
    question = "How would you handle mold remediation in a laundry room?"
    core.llm.answer = AsyncMock(return_value="")
    assert "HEPA" in (await core.process(session, question)).text
    core.llm.answer.assert_awaited_once()
    core.knowledge.prepared_answers = PreparedAnswers([])
    assert "HEPA" not in (await core.process(session, question)).text
    assert session.state.stage == "issue"


@pytest.mark.parametrize("question", [
    "Do you not do mold removal?", "What about mold removal and my asthma?",
    "Will you guarantee the drainage will last forever?", "Is my foundation safe?",
    "Can you tell me how much mold remediation costs?", "What about roofing?",
])
def test_no_borrowing_an_unrelated_answer(core, question):
    assert not core.knowledge.prepared_answers.match(question, topic="foundation_repair")


def test_comparison_includes_both_approved_services(project_root):
    kb = KnowledgeBase(project_root / "knowledge")
    facts = kb.answer_context("How is basement waterproofing different from crawl space encapsulation?")
    assert "vapor barrier" in facts and "grading" in facts and len(facts) <= 1200
    mixed = kb.answer_context("How do you handle mold in a basement with water damage?")
    assert "HEPA" in mixed and "water extraction" in mixed and len(mixed) <= 1200
    assert "Ask whether" not in kb.answer_context("How does water damage restoration work?")


@pytest.mark.asyncio
async def test_account_has_room_for_specifics_and_discards_unsupported_answers(core):
    grok = GrokAccountLLM(replace(core.settings, local_ai_only=False))
    reply = "We check where the water enters. The slope of the ground can be part of that inspection."
    grok._chat = AsyncMock(side_effect=[reply, "UNKNOWN", "We'll schedule it.", TimeoutError()])
    assert await grok.answer("What do you look at?", "Check grading and water entry.") == reply
    messages = grok._chat.call_args.args[0]
    assert "under 12" not in messages[0]["content"] and "FACTS" in messages[0]["content"]
    assert grok._chat.call_args.kwargs["max_tokens"] >= 64
    for _ in range(3):
        assert await grok.answer("When?", "No schedule.") == ""
    assert not safe_answer("I'll verify your account.")


def test_region_questions_skip_slow_second_decode_without_changing_water_or_contacts():
    assert not needs_conversation_recovery("issue", "do you guys service northern michigan")
    assert not needs_conversation_recovery("issue", "WHAT DO YOU GUYS DO")
    assert not needs_conversation_recovery("issue", "TRAVERS CITY MICHIGAN")
    assert needs_conversation_recovery("issue", "do you guys do efforts")
    assert needs_conversation_recovery("water_condition", "still coming in in Northern Michigan")
    assert needs_conversation_recovery("issue", "my address is in Northern Michigan")


@pytest.mark.asyncio
@pytest.mark.parametrize("question,detail", [
    ("What's the difference between water damage restoration and basement waterproofing?", "already inside"),
    ("How do you check a basement that smells musty after a rainstorm?", "humidity"),
    ("How can crawl space encapsulation help with condensation?", "dehumidifier"),
    ("What kinds of properties does Floodman help?", "commercial property owners"),
])
async def test_approved_explanations_are_immediate_even_when_account_is_slow(core, question, detail):
    core.llm.answer = AsyncMock(side_effect=AssertionError("No account wait needed"))
    call = core.create_session("approved-explanation")
    reply = await core.process(call, question)
    assert detail in reply.text and call.state.stage == "issue"
    assert not call.state.description and not core.notifier.sent


def test_comparison_needs_both_approved_documents(core):
    q = "What's the difference between water damage restoration and basement waterproofing?"
    docs = core.knowledge.search(q)
    for category in ("water_damage", "waterproofing"):
        other = [d for d in docs if d.category != category]
        assert not core.knowledge.conversation_answer(q, intent_query=q, documents=other)


@pytest.mark.asyncio
@pytest.mark.parametrize("question,detail", [
    ("What might you inspect on a bowing foundation wall?", "shifted"),
    ("What tools might you use to dry a room after water damage?", "dehumidifiers"),
    ("What does HEPA vacuuming have to do with mold cleanup?", "HEPA"),
])
async def test_detailed_questions_try_the_model_then_use_approved_process(core, question, detail):
    core.llm.answer = AsyncMock(return_value="")
    call = core.create_session("detail-recovery")
    reply = await core.process(call, question)
    core.llm.answer.assert_awaited_once()
    assert detail in reply.text and call.state.stage == "issue"


@pytest.mark.parametrize("configured,allowed", [(2, 2), (4, 4), (6, 6), (15, 6)])
def test_account_knowledge_timeout_stays_bounded(core, configured, allowed):
    provider = GrokAccountLLM(replace(core.settings, local_ai_only=False, grok_account_timeout_seconds=configured))
    assert provider.knowledge_timeout == allowed
