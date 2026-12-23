"""Synthetic calls for the guided answering profile. Never deliver a real message."""
import pytest

from app.config import Settings
from app.conversation import memory
from app.guided_intake import offer_reply
from app.intake import spoken_address, spoken_phone
from app.streaming_stt import needs_conversation_recovery
from app.voice_core import call_completed
from test_conversation import core


@pytest.fixture
def agent(core):
    core.settings.guided_intake = True
    return core


def test_profile_flag(monkeypatch, tmp_path):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FLOODMAN_GUIDED_INTAKE", "true")
    assert Settings.from_env().guided_intake
    monkeypatch.setenv("FLOODMAN_GUIDED_INTAKE", "false")
    assert not Settings.from_env().guided_intake


async def turns(agent, session, *texts):
    replies = []
    for text in texts:
        reply = await agent.process(session, text)
        assert reply.text.count("?") <= 1
        replies.append(reply)
    return replies


@pytest.mark.asyncio
async def test_wait_for_acceptance_and_recover_supplied_details(agent):
    session = agent.create_session("bridge", "+12315550123")
    state = session.state
    initial, when, detail = await turns(
        agent, session, "I noticed a crack in the foundation wall yesterday.",
        "How long until you call back?", "Yes, my name is Jordan Miller",
    )
    assert "Would that work" in initial.text and "name" not in initial.text
    assert "24 hours" in when.text and "name" not in when.text
    assert state.stage == "confirm_name" and "Jordan Miller" in detail.text
    assert not state.confirmations and not agent.notifier.sent
    phone = await agent.process(session, "Yes")
    assert state.stage == "confirm_phone" and "phone" not in state.confirmations
    assert "two three one, five five five, zero one, two three" in phone.text
    assert "caller id" not in phone.text.lower()
    retry, new = await turns(agent, session, "No", "two three one five five five zero one nine nine")
    assert "callback number" in retry.text and "zero one, nine nine" in new.text
    assert state.phone == "+12315550199" and not state.confirmations.get("phone")
    ask = await agent.process(session, "Mhm")
    assert state.stage == "address" and "ZIP" in ask.text
    assert state.confirmations["phone"] == "+12315550199"


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [
    "Do you put on asphalt shingle roofs?", "I need metal roof repair", "Do you do roofing?",
    "Do you install shingles?", "What would it cost to replace asphalt shingles?",
])
async def test_roofing_is_excluded_and_decline_never_starts_collection(agent, first):
    session = agent.create_session("roof")
    reply = await agent.process(session, first)
    assert session.state.service_status == "unsupported" and "don't do roofing" in reply.text
    assert session.state.stage == "callback_offer" and "name" not in reply.text.lower()
    refusal, close = await turns(agent, session, "No thanks", "No, goodbye")
    assert "something else" in refusal.text and close.end_call and not close.transfer_number
    assert not session.state.name and not session.state.confirmations and not agent.notifier.sent
    assert not call_completed(session)


@pytest.mark.asyncio
async def test_roofing_after_message_offer_and_during_intake(agent):
    session = agent.create_session("roof-topic")
    replies = await turns(agent, session, "Can I speak to someone?", "Yes", "Replacing asphalt shingles")
    assert "don't do roofing" in replies[-1].text and session.state.stage == "callback_offer"
    await turns(agent, session, "Yes")
    assert session.state.stage == "name"
    answer = await agent.process(session, "Do you offer free estimates on roofs?")
    assert answer.text == "We don't do roofing." and session.state.stage == "name"
    assert not session.state.name and not agent.notifier.sent


@pytest.mark.asyncio
@pytest.mark.parametrize(("question", "entry"), [
    ("How much are the estimates?", "company-free-inspection"),
    ("How much is an inspection?", "company-free-inspection"),
    ("Do you fix cracks in foundations?", "foundation-concerns"),
    ("Do you guys encapsulate crawlspaces?", "crawl-service"),
])
async def test_common_variations_get_the_reviewed_answer(agent, question, entry):
    session = agent.create_session("reviewed")
    reply = await agent.process(session, question)
    assert reply.text == agent.knowledge.prepared_answers.by_id[entry].answer
    assert session.state.stage == "issue" and not agent.notifier.sent


def test_price_of_project_is_not_price_of_estimate(agent):
    bank = agent.knowledge.prepared_answers
    assert not bank.match("How much is a foundation repair?")
    assert not bank.match("How much are the estimates for repairing my roof?")
    assert not bank.match("Do you guarantee you can fix cracks in foundations?")


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["May I speak with Susan?", "Can I talk to a technician?", "I want a real person", "Can I speak with someone in the office?"])
async def test_person_requests_explain_once_then_take_a_short_message(agent, caller):
    session = agent.create_session("person", "+12315550123")
    a,b,c = await turns(agent, session, caller, "Why can't I just talk to her?", "Sure")
    assert "directly" in a.text and "name" not in a.text and b.text != a.text
    assert not any(r.transfer_number for r in (a,b,c))
    assert "pass along" in c.text and session.state.stage == "message_topic"
    rest = await turns(agent, session, "It's about my invoice.", "Sam Jones", "Yes", "Yeah", "No thanks")
    assert not any("service address" in r.text or "email" in r.text for r in rest)
    assert caller in session.state.description and rest[-1].end_call and session.state.completed
    assert agent.notifier.sent == [("completed_intake", False)]


@pytest.mark.asyncio
async def test_office_property_message_and_missing_parts(agent):
    session = agent.create_session("person-property", "+12315550123")
    await turns(agent, session, "Can I talk to Mike?", "Okay", "Water damage in the kitchen",
                "Sam Miller", "Yep", "Sure")
    assert session.state.stage == "address"
    first, second, readback = await turns(agent, session, "Maple St, Traverse City", "123", "four nine six eight four")
    assert "street number" in first.text and "ZIP" in second.text and "Maple" not in second.text
    assert "one, two, three, Maple Street" in readback.text
    assert session.state.address == "123 Maple St, Traverse City 49684"
    assert session.state.stage == "confirm_address" and "address" not in session.state.confirmations
    await agent.process(session, "yes")
    assert session.state.stage == "anything_else" and not agent.notifier.sent


@pytest.mark.asyncio
async def test_short_topic_and_volunteered_contact(agent):
    session = agent.create_session("message", "+12315550123")
    replies = await turns(agent, session, "Can I leave a message?", "Yes", "My name is Jordan Miller, please ask Mike to call about the order.")
    assert "pass along" in replies[1].text
    assert session.state.name == "Jordan Miller" and session.state.stage == "confirm_name"
    assert "order" in session.state.description


@pytest.mark.asyncio
@pytest.mark.parametrize("text", ["I have a question about billing.", "I'm calling about a job application.", "I'm a vendor."])
async def test_light_intake_without_property(agent, text):
    session = agent.create_session("short", "+12315550123")
    replies = await turns(agent, session, text, "Sure", "Pat Miller", "Yes", "Yes")
    assert "callback" in replies[0].text and "first and last" in replies[1].text
    assert session.state.stage == "anything_else"


@pytest.mark.asyncio
async def test_give_me_a_sec_does_not_advance_or_speak(agent):
    session = agent.create_session("thinking")
    await agent.process(session, "Could I talk with a technician?")
    reply = await agent.process(session, "Give me a sec")
    assert not reply.text and reply.wait_for_caller and session.state.stage == "callback_offer"
    assert all(r.wait_for_caller for r in [await agent.no_input(session), await agent.no_input(session)])
    assert "callback" in (await agent.no_input(session)).text
    assert session.state.stage == "callback_offer"


@pytest.mark.asyncio
@pytest.mark.parametrize("phrase", ["Call from Google", "Google call", "Call from Google Assistant"])
async def test_screening_only_at_start(agent, phrase):
    session = agent.create_session("screen")
    first = await agent.process(session, phrase)
    assert first.wait_for_caller and not first.text and not session.state.description
    assert (await agent.process(session, "Hello")).text == agent.greeting()
    assert not (await agent.process(session, phrase)).wait_for_caller


@pytest.mark.asyncio
async def test_emergency_preempts_offer_and_does_not_wait_for_contact(agent):
    agent.settings.emergency_transfer_number = "+12315550111"
    session = agent.create_session("emergency")
    await agent.process(session, "Can I speak with someone?")
    reply = await agent.process(session, "My basement is flooding and the water is rising.")
    assert reply.transfer_number == agent.settings.emergency_transfer_number
    assert session.state.urgency == "emergency" and agent.notifier.sent == [("emergency", True)]


@pytest.mark.asyncio
@pytest.mark.parametrize("first", ["Can you book an inspection?", "I need to change my appointment.", "Can you confirm my visit?"])
async def test_cannot_book_or_confirm_visit(agent, first):
    session = agent.create_session("schedule")
    reply = await agent.process(session, first)
    assert "can't" in reply.text and session.state.stage == "callback_offer"
    assert reply.text.count("?") == 1 and "name" not in reply.text
    assert not agent.notifier.sent


@pytest.mark.asyncio
async def test_estimate_question_buy_in_then_no_duplicate_offer(agent):
    session = agent.create_session("estimate")
    replies = await turns(agent, session, "Do you do estimates?", "How soon can I get one?",
                          "Okay, I'd like one, please.", "A crack in the foundation wall.", "Last week.")
    assert "available times" in replies[1].text and "Would you like" in replies[1].text
    assert "take a look at" in replies[2].text and session.state.stage == "name"
    assert sum("Would you like" in r.text for r in replies) == 1


@pytest.mark.asyncio
async def test_late_question_returns_floor_and_stops_on_yes(agent):
    session = agent.create_session("wrap", "+12315550123")
    session.state.stage = "anything_else"
    memory(session.state)["wrapup_asked"] = True
    question = await agent.process(session, "Are your estimates free?")
    assert "free inspections" in question.text and "cover your question?" in question.text
    assert not question.end_call and "anything else" not in question.text.lower()
    unclear = await agent.process(session, "No")
    assert not unclear.end_call and "clear up" in unclear.text
    another = await agent.process(session, "How do you handle water damage?")
    assert "Did that help?" in another.text and not another.end_call
    assert (await agent.process(session, "Yes")).end_call


@pytest.mark.asyncio
async def test_side_question_does_not_confirm_contact(agent):
    session = agent.create_session("already-collecting", "+12315550123")
    session.state.stage = "confirm_phone"
    memory(session.state)["contact_started"] = True
    session.state.description = "Basement crack"
    first, resumed = await turns(agent, session, "Can I talk to the office?", "Sure")
    assert "message" in first.text and "best number" in resumed.text
    assert "phone" not in session.state.confirmations and session.state.stage == "confirm_phone"


@pytest.mark.asyncio
async def test_missing_town_and_zip_ask_once_and_no_invented_numbers(agent):
    session = agent.create_session("partial")
    session.state.stage = "address"
    first, second, after = await turns(agent, session, "123 Maple Road", "Traverse City", "Maybe later")
    assert "town" in first.text and "ZIP" in second.text
    assert "right address" in after.text and "123 Maple Road, Traverse City" == session.state.address
    assert "address" not in session.state.confirmations


@pytest.mark.parametrize("text", ["Yes, but no calls", "Yes, but wait", "I don't know", "Can you call tomorrow?", "I need help"])
def test_unclear_words_cannot_accept_an_offer(text):
    assert not offer_reply(text)


def test_spoken_details_only_expand_address_suffixes_and_group_digits():
    assert spoken_address("123 Thousand Oaks Blvd, St. Ignace").endswith("Thousand Oaks Boulevard, St. Ignace")
    assert spoken_phone("+12315550123", grouped=True) == "two three one, five five five, zero one, two three"


@pytest.mark.asyncio
async def test_refusing_zip_keeps_partial_street_unconfirmed(agent):
    session = agent.create_session("no-zip")
    state = session.state
    state.stage = "address"
    state.name, state.phone = "Sam Jones", "+12315550123"
    state.confirmations.update(name=state.name, phone=state.phone)
    await turns(agent, session, "123 Main Street, Traverse City", "I don't know")
    assert state.stage == "email"
    assert state.metadata["unconfirmed_address"] == "123 Main Street, Traverse City"
    assert state.confirmations["address"] != state.address


@pytest.mark.asyncio
async def test_unknown_contact_and_identity(agent):
    session = agent.create_session("no-number")
    who = await agent.process(session, "Are you a human?")
    assert "Avery" in who.text and "automated" in who.text and session.state.stage == "issue"
    await turns(agent, session, "I'm a vendor.", "Yes", "Yes please")
    assert session.state.stage == "name" and not session.state.name
    await turns(agent, session, "Sam Jones", "Yes")
    assert session.state.stage == "phone" and not session.state.phone


@pytest.mark.asyncio
async def test_callback_complaint_takes_a_note_without_claiming_to_access_history(agent):
    session = agent.create_session("complaint")
    reply = await agent.process(session, "Why has nobody called me back?")
    assert "frustrating" in reply.text and session.state.stage == "callback_offer"
    assert "sorry" not in reply.text and "name" not in reply.text
    await agent.process(session, "Yes")
    assert session.state.stage == "message_topic"


@pytest.mark.asyncio
async def test_early_goodbye_ends_offer_and_interrupted_farewell_can_resume(agent):
    session = agent.create_session("goodbye")
    await agent.process(session, "Can I speak to Jim?")
    assert (await agent.process(session, "Goodbye")).end_call
    assert not (await agent.process(session, "Sure")).end_call
    assert session.state.stage == "message_topic" and not agent.notifier.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("last", ["NO THAT'S ALL GOOD BY", "No, good bye.", "No, I'm all set", "That's it"])
async def test_spoken_farewell_ends_offer_once(agent, last):
    session = agent.create_session("spoken-farewell")
    await agent.process(session, "Do you do roofing too?")
    reply = await agent.process(session, last)
    assert reply.end_call and "Goodbye" in reply.text
    assert "message" not in reply.text and not agent.notifier.sent


@pytest.mark.asyncio
async def test_extra_words_are_not_a_farewell(agent):
    session = agent.create_session("still-speaking")
    await agent.process(session, "Can I speak with someone?")
    reply = await agent.process(session, "Before I say good by, do you handle mold?")
    assert not reply.end_call and session.state.stage == "callback_offer"


@pytest.mark.parametrize("question", [
    "DO YOU FIX CRACKS IN FOUNDATIONS", "DO YOU ENCAPSULATE CRAWLSPACES",
    "DO YOU DO ROOFING TOO", "DO YOU GUYS INSTALL ASPHALT SHINGLES",
])
def test_clear_service_questions_do_not_wait_for_second_transcription(question):
    assert not needs_conversation_recovery("issue", question)
    assert needs_conversation_recovery("water_condition", question)
    assert needs_conversation_recovery("issue", question + " MY ADDRESS IS 123 MAIN STREET")
    assert needs_conversation_recovery("issue", "DO YOU DO SOMETHING TOO")
