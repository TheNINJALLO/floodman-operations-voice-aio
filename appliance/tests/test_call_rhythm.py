"""Conversation and telephone regressions using synthetic callers only."""
import asyncio
from dataclasses import replace

import pytest

from app.company_conversation import estimate_inquiry, estimate_wait
from app.conversation import memory
from app.intake import address_answer, detect_flood_emergency, spoken_address
from app.speech_activity import SpeechActivity
from app.streaming_stt import StreamingLocalSTT, needs_conversation_recovery
from app.voice_core import call_completed, call_end_action
from test_company_conversation import ContextModel
from test_conversation import core
from test_local_streaming_trial import FakeRecognizer


@pytest.mark.asyncio
async def test_late_estimate_questions_are_a_conversation_not_an_added_message(core):
    session = core.create_session("late-estimate", "+12315550100")
    state = session.state
    state.stage = "anything_else"
    state.confirmations["phone"] = state.phone
    state.description = "Basement has been damp since the rain."
    memory(state)["wrapup_asked"] = True
    core.settings.callback_sla_hours = 12
    offer = await core.process(session, "Uh I was just checking if you gets to estimates for that")
    assert "free inspections" in offer.text.lower()
    for text in ("And how soon can I get one", "Of how long before I can get someone for an estimate"):
        reply = await core.process(session, text)
        assert "call" in reply.text and "within 12 hours" in reply.text and "schedule here" in reply.text
        assert "leave a message" not in reply.text and "will be there" not in reply.text
        assert reply.text in core.warm_phrases()
        assert not reply.end_call and not reply.transfer_number and state.stage == "anything_else"
    assert state.description == "Basement has been damp since the rain."
    assert not core.notifier.sent
    assert (await core.process(session, "Thank you")).end_call
    assert len(core.notifier.sent) == 1


@pytest.mark.parametrize("question", [
    "How long before I can get an estimate",
    "How soon can I get an inspection?",
    "What's the wait for a free estimate",
    "How far out are you for estimates",
    "When could someone come out to give us an estimate",
    "How many days until I can get an inspection?",
])
@pytest.mark.asyncio
async def test_estimate_wait_does_not_start_intake_or_book_a_visit(core, question):
    session = core.create_session("waiting", "+12315550100")
    answer = await core.process(session, question)
    assert "If you leave a message" in answer.text and "call back within 24 hours" in answer.text
    assert session.state.stage == "issue" and not session.state.description
    assert not session.state.confirmations and not core.notifier.sent


@pytest.mark.parametrize("question", [
    "How long is an estimate valid?", "How long does an inspection take?",
    "How much do you charge for an estimate?", "I want to get an estimate.",
    "Do you give estimates?", "I'd like to reschedule my inspection.",
    "When does my estimate expire?", "How long does drying take?",
    "How soon can I get one?", "How soon?", "How long will the inspection last?",
])
def test_estimate_wait_avoids_wrong_topics(question):
    assert not estimate_wait(question)


@pytest.mark.parametrize("question", [
    "How soon can I get an estimate if the water is rising?",
    "How soon can I get an estimate? Is the water rising?",
    "How soon can I get an estimate? The water is rising?",
    "How soon can I get an estimate? The water is not rising.",
    "How soon can I get an estimate? The water is rising but it's stopped.",
    "How soon can I get an estimate? The basement flooded yesterday.",
])
def test_timing_questions_do_not_authorize_transfers(question):
    assert not detect_flood_emergency(question)


@pytest.mark.asyncio
@pytest.mark.parametrize("separator", ["? ", " "])
async def test_wait_followup_scope_and_safety(core, separator):
    assert estimate_inquiry("I was curious whether you folks offer estimates for this")
    assert not estimate_inquiry("I don't want to get estimates for that")
    a = core.create_session("questions")
    b = core.create_session("different-call")
    await core.process(a, "Do you do estimates?")
    assert not memory(b.state).get("company_dialogue")
    await core.process(a, "What do you do for water damage?")
    assert not memory(a.state)["company_dialogue"].get("estimate_followup")
    emergency = await core.process(a, "How soon can I get an estimate" + separator + "The basement water is rising fast.")
    assert a.state.urgency == "emergency"
    assert emergency.transfer_number == core.settings.emergency_transfer_number
    assert core.notifier.sent


@pytest.mark.asyncio
async def test_request_referring_to_last_offer_keeps_the_subject_without_booking(core):
    session = core.create_session("visit-request")
    await core.process(session, "Do you do estimates?")
    await core.process(session, "How soon?")
    reply = await core.process(session, "Okay, could I get one please?")
    assert "take a look at" in reply.text and reply.text.count("?") == 1
    assert session.state.stage == "service_detail" and "estimate" in session.state.description
    assert not core.notifier.sent and not reply.transfer_number
    await core.process(session, "There is a crack in the foundation")
    assert session.state.service_key == "foundation_repair"


@pytest.mark.asyncio
async def test_streamed_estimate_followups_do_not_wait_for_a_redundant_decode(core):
    session = core.create_session("spoken-visit")
    for text in ("DO YOU GUISE DO ESTIMATES", "HOW SOON COULD I GET ONE", "O K I'D LIKE ONE PLEASE"):
        assert not needs_conversation_recovery("issue", text)
        reply = await core.process(session, text)
    assert "take a look at" in reply.text and session.state.stage == "service_detail"
    assert needs_conversation_recovery("water_condition", "HOW SOON COULD I GET ONE")
    assert needs_conversation_recovery("issue", "O K I WOULD NOT LIKE ONE PLEASE")
    assert needs_conversation_recovery("issue", "HOW SOON COULD I GET ONE MY NUMBER IS")


@pytest.mark.asyncio
async def test_request_during_phone_confirmation_is_never_a_yes(core):
    session = core.create_session("request-in-intake", "+12315550100")
    session.state.stage = "confirm_phone"
    await core.process(session, "Is the estimate free?")
    reply = await core.process(session, "Yes, I'd like one.")
    assert "request for an estimate" in reply.text and not core.notifier.sent
    assert session.state.stage == "confirm_phone" and "phone" not in session.state.confirmations


@pytest.mark.asyncio
async def test_readbacks_vary_but_still_wait_for_explicit_confirmation(core):
    session = core.create_session("readback", "+12315550100")
    s = session.state
    s.stage = "name"
    s.description = "A crack in the basement wall."
    first = await core.process(session, "Jordan Smith")
    assert "Jordan Smith" in first.text and s.stage == "confirm_name"
    retry = await core.process(session, "No")
    assert "full name" in retry.text and s.stage == "name" and not s.name
    correction = await core.process(session, "Jordan Miller")
    assert "Jordan Miller" in correction.text and "Smith" not in correction.text
    assert "Did I get that right?" in correction.text and "name" not in s.confirmations
    phone = await core.process(session, "Yes")
    assert "best number" in phone.text and s.confirmations["name"] == "Jordan Miller"
    question = await core.process(session, "Yes")
    assert "Thanks for confirming" in question.text and s.stage == "address"
    address = await core.process(session, "1-2-3 Main Street, Traverse City, Michigan")
    assert "one, two, three" in address.text and "right address" in address.text
    assert "address" not in s.confirmations and s.stage == "confirm_address"
    email_prompt = await core.process(session, "Yes")
    assert s.stage == "email" and email_prompt.text.startswith("And ")
    email = await core.process(session, "sam at example dot com")
    assert email.speech_part_speeds[0] == core.settings.email_readback_speed
    assert s.stage == "confirm_email" and "email" not in s.confirmations
    assert all(r.text.count("?") == 1 for r in (first, retry, correction, phone, question, address, email_prompt, email))
    assert not core.notifier.sent


@pytest.mark.parametrize("number", ["1, 2, 3,", "1-2-3", "123", "one two three"])
def test_spelled_house_digits_have_one_readback(number):
    address = address_answer(number + " Main Street, Unit 4-B")
    assert address == "123 Main Street, Unit 4-B"
    assert spoken_address(address).startswith("one, two, three, Main Street")


@pytest.mark.parametrize("address", ["12-34 Oak Rd", "1-2 Pine Lane", "32 4th Ave", "100 Main St, Apt 1-2-3"])
def test_preserve_ranges_numbered_streets_and_units(address):
    assert address_answer(address) == address


@pytest.mark.asyncio
async def test_context_for_grok_uses_only_current_approved_reply(core):
    core.llm = ContextModel()
    session = core.create_session("followup")
    first = await core.process(session, "How does crawl space encapsulation work?")
    assert first.text and not core.llm.calls
    core.knowledge.conversation_answer = lambda *a, **kw: ""
    core.knowledge.direct_answer = lambda *_: ""
    core.business.direct_answer = lambda *_: ""
    await core.process(session, "Why might that matter if the area stays damp?")
    assert first.text[:80] in core.llm.calls[-1][2]
    await core.process(session, "What about a crack in the foundation in winter?")
    assert first.text[:80] not in core.llm.calls[-1][2]
    assert "We can inspect the moisture" not in core.llm.calls[-1][2]
    assert session.state.stage == "issue" and not core.notifier.sent


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["service_detail", "name", "address", "confirm_phone", "email", "timing_summary"])
async def test_caller_can_end_partial_intake_without_completing_or_confirming_it(core, stage):
    session = core.create_session("early-farewell")
    session.state.stage = stage
    session.state.description = "A damp wall"
    assert call_end_action(session) == ("fallback_callback", "no_input")
    reply = await core.process(session, "That's all I needed. Goodbye.")
    assert reply.end_call and not reply.transfer_number and "?" not in reply.text
    assert not session.state.confirmations and not call_completed(session)
    assert call_end_action(session) == ("caller_hangup", "caller_hangup")
    assert session.state.description == "A damp wall" and not core.notifier.sent
    await core.disconnect(session)
    assert core.notifier.sent == [("partial_hangup", True)]


@pytest.mark.asyncio
async def test_interrupted_early_goodbye_keeps_the_original_correction_context(core):
    session = core.create_session("resume-contact")
    session.state.stage = "confirm_address"
    session.state.address = "100 Main Street"
    assert (await core.process(session, "Thanks, bye.")).end_call
    reply = await core.process(session, "No, it's 101 Main Street")
    assert not reply.end_call and session.state.stage == "confirm_address"
    assert "101 Main" in session.state.address and "address" not in session.state.confirmations
    assert not memory(session.state).get("farewell_from") and not core.notifier.sent


@pytest.mark.asyncio
async def test_goodbye_embedded_in_a_question_or_detail_is_not_final(core):
    session = core.create_session("not-a-goodbye")
    session.state.stage = "service_detail"
    reply = await core.process(session, "Before I say goodbye, there's a crack in the foundation.")
    assert not reply.end_call and "crack" in session.state.description
    other = core.create_session("question-only-goodbye")
    await core.process(other, "Do you offer estimates?")
    assert (await core.process(other, "Goodbye.")).end_call
    assert call_end_action(other) == ("completed", "completed")
    await core.disconnect(other)
    assert not core.notifier.sent


VOICE = (1000).to_bytes(2, "little", signed=True) * 160
SECOND = (1400).to_bytes(2, "little", signed=True) * 160
QUIET = bytes(320)


@pytest.fixture
def contact_stt(core, monkeypatch):
    class Gate:
        def __init__(self, *_): pass
        def reset(self): pass
        def probability(self, frame): return float(frame in (VOICE, SECOND))

    monkeypatch.setattr("app.streaming_stt.SileroGate", Gate)
    stt = StreamingLocalSTT(replace(core.settings, sherpa_whisper_fallback=True))
    stt.recognizer = FakeRecognizer("never use this partial")
    stt.fallback._model = object()
    return stt


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["confirm_phone", "name", "phone", "address", "email"])
async def test_contact_overlaps_decode_but_waits_for_whole_silence(contact_stt, stage):
    stt = contact_stt
    seen, calls = [], []
    async def decode(pcm, rate, *, contact):
        assert rate == 8000 and contact
        calls.append(len(seen))
        return "complete"
    stt.fallback.transcribe = decode
    async def frames():
        for chunk in [VOICE]*10 + [QUIET]*90:
            seen.append(chunk)
            yield chunk
    stream = stt.stream_turns(frames(), get_stage=lambda: stage)
    turn = await anext(stream)
    assert turn.text == "complete"
    assert len(calls) == 1 and calls[0] < len(seen)
    expected = {"confirm_phone": 300, "email": 1600}.get(stage, 650)
    assert expected <= 20 * (len(seen) - 10) < expected + 20
    await stream.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("reset", [False, True])
async def test_spelling_pause_or_reset_discards_early_decode(contact_stt, reset):
    stt = contact_stt
    activity = SpeechActivity()
    clips = []
    async def decode(pcm, rate, *, contact):
        clips.append(pcm)
        return "whole" if SECOND in pcm else "discard me"
    stt.fallback.transcribe = decode
    async def frames():
        for chunk in [VOICE]*10 + [QUIET]*45:
            yield chunk
        activity.reset_requested = reset
        for chunk in [SECOND]*10 + [QUIET]*85:
            yield chunk
    replies = [t.text async for t in stt.stream_turns(frames(), get_stage=lambda: "email", activity=activity)]
    assert replies == ["whole"] and len(clips) == 2
    assert (VOICE in clips[-1]) is not reset


@pytest.mark.asyncio
@pytest.mark.parametrize("result", ["empty", "error", "noise"])
async def test_ambiguous_contact_retries_with_complete_recording(contact_stt, result):
    calls = []
    async def decode(pcm, rate, *, contact):
        calls.append(pcm)
        if len(calls) == 1:
            if result == "error":
                raise RuntimeError("early decoder unavailable")
            return "partial" if result == "noise" else ""
        return "full"
    contact_stt.fallback.transcribe = decode
    async def frames():
        quiet = [QUIET] * 33
        if result == "noise":
            quiet[15] = (180).to_bytes(2, "little") * 160
        for chunk in [VOICE]*10 + quiet:
            yield chunk
    replies = [t.text async for t in contact_stt.stream_turns(frames(), get_stage=lambda: "name")]
    assert replies == ["full"] and len(calls) == 2 and len(calls[-1]) == 43 * 320


@pytest.mark.asyncio
async def test_no_cross_caller_decode_or_queue(contact_stt):
    ready = asyncio.Event()
    release = asyncio.Event()
    async def decode(pcm, rate, *, contact):
        if pcm == VOICE:
            ready.set()
            await release.wait()
            return "first"
        return "second"
    contact_stt.fallback.transcribe = decode
    task = contact_stt._prepare_contact(VOICE)
    await ready.wait()
    try:
        assert contact_stt._prepare_contact(SECOND) is None
        async def frames():
            for chunk in [SECOND]*10 + [QUIET]*33:
                yield chunk
        turns = [t.text async for t in contact_stt.stream_turns(frames(), get_stage=lambda: "name")]
        assert turns == ["second"]
    finally:
        release.set()
        assert await task == "first"
    assert contact_stt._contact_worker is None
