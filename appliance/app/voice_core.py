from __future__ import annotations

import logging
import re
from dataclasses import dataclass

from app.business import BusinessDirectory
from app.config import Settings
from app.call_style import GREETING, INTRODUCTION, IDENTITY, FAREWELL, estimate_availability, farewell_body, extra_acknowledgment
from app import company_conversation as company
from app import guided_intake as guided
from app.call_diagnostics import emit_current
from app.conversation import (
    DETAIL_STAGES, QUESTIONS, capture_volunteered, closing_finished, contact_fields, contact_side_detail, declined, gratitude,
    detail_stage, hold_requested, identity_question, last_name_answer, memory, name_answer, phone_answer, request_kind, unfinished_turn,
)
from app.db import Database
from app.intake import (
    clean,
    address_answer,
    classify_service,
    classify_property_context,
    detect_emergency,
    detect_flood_emergency,
    human_requested,
    normalize_confirmation,
    normalize_email,
    normalize_name,
    normalize_phone,
    normalized,
)
from app.intake_flow import collection_question, confirmation_parts, confirmation_question
from app.knowledge import KnowledgeBase
from app.llm import LocalLLM
from app.models import IntakeState, VoiceReply
from app.notifications import TeamNotifier
from app.suite_bridge import BusinessSuiteBridge

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class CallSession:
    call_id: int
    state: IntakeState
    no_input_count: int = 0
    notification_sent: bool = False
    interrupted_prompt_stage: str = ""
    interrupted_from_stage: str = ""
    defer_assistant_recording: bool = False
    introduction_pending: bool = False


def call_completed(session: CallSession) -> bool:
    return bool(session.state.completed or session.state.metadata.get("conversation", {}).get("questions_only_complete"))


def call_end_action(session: CallSession) -> tuple[str, str]:
    """Use the same normal caller exit for an explicit goodbye and a hangup."""
    if call_completed(session):
        return "completed", "completed"
    if session.state.metadata.get("conversation", {}).get("farewell_from"):
        return "caller_hangup", "caller_hangup"
    return "fallback_callback", "no_input"


class VoiceCore:
    """Purpose-built deterministic receptionist with local-AI extraction."""

    EMAIL_CAPTURE_ATTEMPT_LIMIT = 3
    EMAIL_CONFIRMATION_ATTEMPT_LIMIT = 2

    def __init__(
        self,
        settings: Settings,
        database: Database,
        business: BusinessDirectory,
        knowledge: KnowledgeBase,
        llm: LocalLLM,
        notifier: TeamNotifier,
        suite_bridge: BusinessSuiteBridge | None = None,
        briefings=None,
    ):
        self.settings = settings
        self.database = database
        self.business = business
        self.knowledge = knowledge
        self.llm = llm
        self.notifier = notifier
        self.suite_bridge = suite_bridge
        self.briefings = briefings

    def create_session(self, call_uuid: str, caller_number: str = "", called_number: str = "") -> CallSession:
        caller = normalize_phone(caller_number)
        state = IntakeState(
            call_uuid=call_uuid,
            caller_number=caller,
            called_number=normalize_phone(called_number),
            phone=caller,
        )
        if getattr(self.settings, "guided_intake", False):
            memory(state)["guided"] = True
        call_id = self.database.create_call(state)
        return CallSession(call_id=call_id, state=state)

    async def call_started(self, session: CallSession) -> None:
        if self.suite_bridge is not None:
            self.suite_bridge.queue(session.call_id, session.state, "call-started")
        try:
            await self.notifier.call_started(session.call_id, session.state)
        except Exception:
            # A notification outage cannot delay or terminate the greeting.
            logger.exception("Unable to queue call-started notification for call %s", session.state.call_uuid)

    @staticmethod
    def greeting() -> str:
        return GREETING

    def warm_phrases(self) -> tuple[str, ...]:
        """Return the fixed prompts callers are most likely to hear.

        Pre-synthesizing these at startup removes several seconds of generation
        delay from the normal intake path while retaining dynamic confirmation
        playback for the caller's actual details.
        """
        phrases: list[str] = []

        def add(text: str) -> None:
            text = clean(text, 1200)
            if text and text not in phrases:
                phrases.append(text)

        add(self.greeting())
        if getattr(self.settings, "guided_intake", False):
            for prompt in guided.PROMPTS:
                add(prompt)
        add(INTRODUCTION)
        for stage in (
            "property_context",
            "affected_area",
            "timing_summary",
            "source_summary",
            "email",
            "phone",
            "address",
            "name",
            "last_name",
        ):
            add(collection_question(IntakeState(call_uuid="warm", stage=stage)))
        for service_key in (
            "",
            "mold_remediation",
            "water_damage_restoration",
            "foundation_repair",
            "sump_pump_and_drainage",
        ):
            add(collection_question(IntakeState(call_uuid="warm", stage="timing_summary", service_key=service_key)))
        add("I can pass that along. May I have your first and last name, please?")
        add("Is that correct?")
        add("Did I get that right?")
        add("Is that the right address?")
        add("Is that the best number to reach you?")
        add("Thanks for confirming. What's the full service address?")
        add("And what's the best email for you?")
        add("Could you say your full name again?")
        for confirmed in (False, True):
            add(estimate_availability(self.settings.callback_sla_hours, has_callback=confirmed))
        add("Is this the best number to call you back on?")
        add("Sorry, I cut you off.")
        add("I only caught part of that email. Please continue from where you left off, including at and the domain.")
        add("I'm having trouble hearing the email clearly, so I'll have the team confirm it by phone.")
        add("I couldn't confirm that email, so I'll have the team verify it by phone.")
        add("What's the correct email?")
        add("Are you still there? I can wait a moment.")
        add("I'm still here. Say hello when you're ready.")
        add("Go ahead, I'm listening.")
        for index in range(3):
            add(extra_acknowledgment(index))
        add("Thank you. " + QUESTIONS["anything_else"])
        add(farewell_body(self.settings.callback_sla_hours))
        add("You're all set.")
        for text in QUESTIONS.values():
            add(text)
        for text in ("Take your time.", "Hi. What can I help you with?"):
            add(text)
        add("Thanks for calling Floodman. Goodbye.")
        return tuple(phrases)

    def _save(self, session: CallSession) -> None:
        self.database.save_intake(session.call_id, session.state)

    def _assistant(
        self,
        session: CallSession,
        text: str,
        *,
        speech_parts: tuple[str, ...] = (),
        pause_between_parts_ms: int = 0,
        speech_part_speeds: tuple[float | None, ...] = (),
    ) -> VoiceReply:
        text = clean(text, 1200)
        if session.introduction_pending:
            session.introduction_pending = False
            intro = INTRODUCTION
            text = f"{intro} {text}"
            if speech_parts:
                speech_parts = (intro, *speech_parts)
                if speech_part_speeds:
                    speech_part_speeds = (None, *speech_part_speeds)
        self._save(session)
        if not session.defer_assistant_recording:
            self.record_assistant(session, text)
        return VoiceReply(
            text=text,
            speech_parts=speech_parts,
            pause_between_parts_ms=max(0, pause_between_parts_ms),
            speech_part_speeds=speech_part_speeds,
        )

    def record_assistant(
        self, session: CallSession, text: str, *, interrupted: bool = False
    ) -> None:
        """Persist only speech that the caller actually received from the agent."""

        text = clean(text, 1200)
        if not text:
            return
        self.database.add_message(
            session.call_id,
            "assistant",
            text,
            interrupted=interrupted,
        )
        self.database.update_prompt(session.call_id, text)
        if self.suite_bridge is not None:
            self.suite_bridge.queue(session.call_id, session.state, "transcript-updated")

    def _confirmation(self, session: CallSession, field: str, *, prefix: str = "", spell_email: bool = True) -> VoiceReply:
        info = memory(session.state)
        if field == "address" and info.get("guided") and session.state.address:
            asked = info.setdefault("address_parts_asked", [])
            missing = guided.missing_address_part(session.state.address, asked)
            if missing:
                asked.append(missing)
                info["address_part"] = missing
                session.state.stage = "address"
                return self._planned(session, prefix + guided.part_question(missing))
        parts = tuple(part for part in confirmation_parts(session.state, field, spell_email=spell_email) if part)
        speeds: tuple[float | None, ...] = ()
        if field == "email" and parts:
            speeds = (self.settings.email_readback_speed,) + (None,) * (len(parts) - 1)
        if prefix:
            parts = (prefix.strip(), *parts)
            if speeds:
                speeds = (None, *speeds)
        return self._assistant(
            session,
            (prefix + confirmation_question(session.state, field, spell_email=spell_email)).strip(),
            speech_parts=parts,
            pause_between_parts_ms=180 if field == "email" else 300,
            speech_part_speeds=speeds,
        )

    def _current_question(self, state: IntakeState) -> str:
        if state.stage == "callback_offer":
            return guided.RECHECK
        if state.stage == "message_topic":
            return guided.TOPIC
        if state.stage == "address" and memory(state).get("address_part"):
            return guided.part_question(memory(state)["address_part"])
        if state.stage == "anything_else" and memory(state).get("wrapup_asked"):
            return ""
        if state.stage.startswith("confirm_"):
            return confirmation_question(state, state.stage.removeprefix("confirm_"))
        return collection_question(state)

    @staticmethod
    def _question_like(transcript: str) -> bool:
        text = normalized(transcript)
        starters = (
            "what ", "when ", "where ", "who ", "why ", "which ", "how ",
            "do you ", "does floodman ", "can you ", "can i ", "could you ",
            "will you ", "would you ", "should i ", "are you ", "is there ", "is it ",
        )
        return company.is_question(transcript) or text.startswith(starters) or any(
            term in text for term in ("how much", "serve ")
        )

    @staticmethod
    def _starts_intake(transcript: str) -> bool:
        text = normalized(transcript)
        return any(term in text for term in ("estimate", "inspection", "consultation", "appointment"))

    @staticmethod
    def _email_declined(transcript: str) -> bool:
        text = normalized(transcript)
        return text in {
            "skip", "no email", "none", "dont have one", "don t have one", "do not have one",
            "i dont have email", "i don t have email", "i don t have an email", "i do not have email",
        }

    @staticmethod
    def _email_has_domain_marker(value: str) -> bool:
        words = normalized(value).split()
        return "@" in value or "at" in words

    def _capture_email(self, state: IntakeState, transcript: str) -> str:
        """Prefer a fresh complete address while retaining real split spelling.

        If an earlier fragment already contains a domain, the caller's next
        complete address is a restart and must not be appended to that stale
        fragment. A local-part-only fragment can still be joined to a later
        domain, and domain-first audio can be joined in reverse order.
        """
        fragments = [str(value) for value in state.metadata.get("email_fragments", []) if str(value).strip()]
        previous = clean(" ".join(fragments), 320)
        standalone = normalize_email(transcript)
        if standalone and (not previous or self._email_has_domain_marker(previous)):
            return standalone
        if previous:
            combined = normalize_email(f"{previous} {transcript}")
            if combined:
                return combined
            reverse_combined = normalize_email(f"{transcript} {previous}")
            if reverse_combined:
                return reverse_combined
        return standalone

    def _advance_after_unavailable_email(self, session: CallSession, reason: str) -> VoiceReply:
        state = session.state
        state.email = ""
        state.email_status = "unavailable"
        state.confirmations["email"] = "unavailable"
        state.metadata.pop("email_fragments", None)
        state.metadata.pop("email_capture_attempts", None)
        state.metadata.pop("email_confirmation_attempts", None)
        return self._next_reply(session, prefix=reason + " ")

    def _planned(self, session: CallSession, text: str) -> VoiceReply:
        # Prepared conversational wording needs no CPU rewrite before playback.
        return self._assistant(session, text, speech_parts=(text,))

    def _name_reply(self, session: CallSession, *, prefix: str = "") -> VoiceReply:
        info = memory(session.state)
        if len(session.state.name.split()) == 1 and not info.get("last_name_asked"):
            info["last_name_asked"] = True
            session.state.stage = "last_name"
            return self._planned(session, prefix + collection_question(session.state))
        session.state.stage = "confirm_name"
        return self._confirmation(session, "name", prefix=prefix)

    def _acknowledge_extra(self, session: CallSession, transcript: str = "") -> VoiceReply:
        info = memory(session.state)
        index = info.get("wrapup_ack_count", 0)
        info.update(wrapup_ack_count=index + 1, wrapup_followup=True)
        info.pop("wrapup_silence_cue", None)
        return self._planned(session, extra_acknowledgment(index, transcript))

    def _offer_callback(self, session: CallSession, text: str, *, need_topic: bool = False) -> VoiceReply:
        state = session.state
        info = memory(state)
        if state.stage != "callback_offer":
            info["offer_resume"] = state.stage if info.get("contact_started") else ""
            info.pop("offer_repeated", None)
        info["need_topic"] = need_topic
        state.stage = "callback_offer"
        self._clear_interrupted_prompt(session)
        return self._planned(session, text)

    def _answer_offer(self, session: CallSession, transcript: str) -> VoiceReply | None:
        state = session.state
        info = memory(state)
        decision = guided.offer_reply(transcript)
        if not decision and re.match(r"^(?:yes|yeah|sure|okay)[,\s]+(?:my name is|this is|call me at)\b", transcript, re.I):
            capture_volunteered(state, transcript)
            decision = "accept"
        if not decision and info.get("estimate_offer") and company.estimate_request_followup(transcript):
            decision = "accept"
        if guided.message_pushback(transcript) and info.get("person_requested"):
            return self._planned(session, "I can't reach someone directly from here. Would a callback work instead?")
        if not decision:
            return None
        if decision == "decline":
            info.pop("need_topic", None)
            info.pop("offer_resume", None)
            info.pop("estimate_offer", None)
            state.stage = "callback_declined"
            return self._planned(session, guided.DECLINED)
        # Agreement to talk is not contact verification or permission to dial.
        info["offer_accepted"] = True
        resume = info.pop("offer_resume", "")
        if info.pop("estimate_offer", False):
            state.description = clean(f"{state.description} Caller requested an estimate.", 4000)
            state.stage = "service_detail"
            info["asked"].append("service_detail")
            return self._planned(session, "Of course. What would you like us to take a look at?")
        if info.pop("need_topic", False):
            state.stage = "message_topic"
            return self._planned(session, guided.TOPIC)
        if resume:
            state.stage = resume
            if resume.startswith("confirm_"):
                return self._confirmation(session, resume.removeprefix("confirm_"))
            return self._planned(session, self._current_question(state) or "Go ahead, I'm listening.")
        return self._next_reply(session)

    def _message_topic(self, session: CallSession, transcript: str) -> VoiceReply:
        state = session.state
        info = memory(state)
        if not declined(transcript) and normalized(transcript) not in {"it s personal", "private", "i d rather not say"}:
            state.description = clean(f"{state.description} {transcript}", 4000)
            capture_volunteered(state, transcript)
        service = classify_service(state.description)
        state.service_key, state.service_status = service["service_key"], service["service_status"]
        property_issue = state.service_status == "supported" or re.search(
            r"\b(?:property|basement|leak|flood|water damage|crawl space|wall crack|house)\b", normalized(transcript)
        )
        info["kind"] = "property_message" if property_issue and state.service_status != "unsupported" else "message"
        return self._next_reply(session)

    def _next_reply(self, session: CallSession, *, prefix: str = "") -> VoiceReply:
        state = session.state
        info = memory(state)
        if info.get("guided") and state.service_key == "roofing" and not state.unsupported_notice_spoken:
            state.unsupported_notice_spoken = True
            return self._offer_callback(session, guided.ROOFING)
        skip_details = info.get("contact_started") or info.get("wrapup_asked") or info.get("kind") == "property_message"
        next_detail = "" if skip_details else detail_stage(state)
        if next_detail:
            state.stage = next_detail
            info["asked"].append(next_detail)
            if prefix and next_detail == "water_condition":
                question = self._current_question(state)
                return self._assistant(session, prefix + question, speech_parts=(prefix.strip(), question))
            return self._planned(session, prefix + self._current_question(state))
        if info.get("guided") and not (info.get("contact_started") or info.get("offer_accepted") or info.get("wrapup_asked")):
            prompt = guided.MESSAGE if info["kind"] == "message" else guided.OFFER
            return self._offer_callback(session, prefix + prompt)
        for field in contact_fields(state):
            confirmation = state.confirmations.get(field)
            if field in info["declined"] or (confirmation and confirmation in {getattr(state, field), "unavailable", "declined"}):
                continue
            if getattr(state, field):
                info["contact_started"] = True
                if field == "name":
                    return self._name_reply(session, prefix=prefix)
                state.stage = f"confirm_{field}"
                return self._confirmation(session, field, prefix=prefix)
            state.stage = field
            if not info.get("contact_started"):
                if not info.get("offer_accepted"):
                    prefix += "I can pass that along. "
                info["contact_started"] = True
            question = collection_question(state)
            if not prefix and field == "address" and state.confirmations.get("phone") == state.phone and state.phone:
                if not info.get("guided"):
                    prefix = "Thanks for confirming. "
            if not prefix and field == "email" and state.confirmations.get("address") == state.address and state.address:
                question = "And what's the best email for you?"
            return self._planned(session, prefix + question)
        state.stage = "anything_else"
        if info.get("wrapup_asked"):
            return self._acknowledge_extra(session)
        info["wrapup_asked"] = True
        return self._planned(session, prefix + "Thank you. " + QUESTIONS["anything_else"])

    async def _after_confirmation(self, session: CallSession) -> VoiceReply:
        state = session.state
        info = memory(state)
        pending = any(field not in info["declined"] and not (state.confirmations.get(field) and state.confirmations[field] in
                      {getattr(state, field), "unavailable", "declined"})
                      for field in contact_fields(state))
        if info.get("finish_after_confirmation") and not pending:
            return await self._finish_intake(session)
        return self._next_reply(session)

    def _unavailable_contact(self, session: CallSession, field: str) -> VoiceReply:
        state = session.state
        state.confirmations[field] = "unavailable"
        if getattr(state, field):
            state.metadata["unconfirmed_" + field] = getattr(state, field)
            setattr(state, field, "")
        if field == "address":
            state.service_area_status, state.service_area_city = "unknown", ""
        return self._next_reply(session, prefix="I'll leave that for the team to confirm. ")

    def _retry_contact(self, session: CallSession, field: str, question: str) -> VoiceReply:
        attempts = memory(session.state).setdefault("contact_attempts", {})
        attempts[field] = attempts.get(field, 0) + 1
        if attempts[field] >= 2:
            return self._unavailable_contact(session, field)
        return self._planned(session, question)

    async def _finish_intake(self, session: CallSession) -> VoiceReply:
        state = session.state
        required = [field for field in contact_fields(state) if field != "email"]
        state.completed = all(getattr(state, field) and state.confirmations.get(field) == getattr(state, field) for field in required)
        state.stage = "done"
        if session.defer_assistant_recording:
            memory(state)["completion_pending"] = True
            self._save(session)
        else:
            await self._notify(session, kind="completed_intake", partial=not state.completed)
        first_name = state.name.split()[0] if state.name and re.fullmatch(r"[A-Za-z][A-Za-z'-]*", state.name.split()[0]) else ""
        opening = f"You're all set, {first_name}." if first_name else "You're all set."
        body = farewell_body(self.settings.callback_sla_hours)
        reply = self._assistant(session, f"{opening} {body}", speech_parts=(opening, body), pause_between_parts_ms=120)
        reply.end_call = True
        return reply

    async def finalize_completion(self, session: CallSession) -> None:
        if session.state.stage == "done" and memory(session.state).pop("completion_pending", False):
            await self._notify(session, kind="completed_intake", partial=not session.state.completed)

    @staticmethod
    def _answers_interrupted_prompt(stage: str, transcript: str) -> bool:
        text = normalized(transcript)
        if not text:
            return False
        if stage.startswith("confirm_"):
            return bool(normalize_confirmation(transcript))
        if stage == "property_context":
            return bool(classify_property_context(transcript))
        if stage == "timing_summary":
            return any(term in text for term in (
                "today", "tonight", "yesterday", "morning", "afternoon", "evening",
                "ago", "week", "month", "year", "just started", "right now", "not sure",
            ))
        if stage == "safety_summary":
            return bool(normalize_confirmation(transcript)) or any(term in text for term in (
                "safety", "electrical", "sewage", "gas", "spark", "wire", "unsafe",
                "danger", "concern", "all safe", "nothing like that",
            ))
        if stage == "water_condition":
            return any(term in text for term in ("water", "damp", "humidity", "moisture", "dry", "wet"))
        if stage == "service_detail":
            return len(text.split()) >= 3
        if stage == "email":
            return True  # Partial spelling is accumulated across turns below.
        if stage == "phone":
            return len(re.sub(r"\D", "", transcript)) >= 7
        if stage == "address":
            return bool(re.search(r"\d", transcript)) or any(
                term in text for term in ("street", "road", "avenue", "drive", "lane", "court", "highway")
            )
        if stage == "affected_area":
            return any(term in text for term in (
                "basement", "crawl", "bathroom", "bedroom", "kitchen", "hallway",
                "wall", "floor", "ceiling", "room", "foundation", "property",
            )) or len(text.split()) >= 6
        if stage == "source_summary":
            return any(term in text for term in (
                "caused", "cause", "pipe", "valve", "leak", "rain", "storm", "drain",
                "pump", "seep", "overflow", "not sure", "dont know", "do not know",
            ))
        if stage in {"name", "last_name"}:
            return bool(re.search(r"[A-Za-z]{2}", transcript))
        return stage == "issue"

    @staticmethod
    def _append_interrupted_continuation(state: IntakeState, previous_stage: str, transcript: str) -> None:
        field = {
            "issue": "description",
            "affected_area": "affected_area",
            "timing_summary": "timing_summary",
            "source_summary": "source_summary",
            "safety_summary": "safety_summary",
            "name": "name",
            "address": "address",
            "water_condition": "affected_area",
            "service_detail": "description",
        }.get(previous_stage)
        if not field:
            return
        current = str(getattr(state, field) or "")
        combined = clean(f"{current} {transcript}", 1000)
        setattr(state, field, normalize_name(combined) if field == "name" else combined)

    def note_prompt_interrupted(self, session: CallSession, *, previous_stage: str, playback_fraction: float) -> None:
        state = session.state
        if playback_fraction >= 0.65 or previous_stage == state.stage or state.stage in {"done", "complete"}:
            return
        session.interrupted_prompt_stage = state.stage
        session.interrupted_from_stage = previous_stage

    @staticmethod
    def _clear_interrupted_prompt(session: CallSession) -> None:
        session.interrupted_prompt_stage = ""
        session.interrupted_from_stage = ""

    def _recover_interrupted_prompt(self, session: CallSession, transcript: str) -> VoiceReply | None:
        state = session.state
        if session.interrupted_prompt_stage != state.stage:
            self._clear_interrupted_prompt(session)
            return None
        previous_stage = session.interrupted_from_stage
        self._clear_interrupted_prompt(session)
        if self._answers_interrupted_prompt(state.stage, transcript):
            return None
        self._append_interrupted_continuation(state, previous_stage, transcript)
        question = self._current_question(state)
        opening = "Go ahead, I'm listening." if memory(state).get("guided") else "Sorry, I cut you off."
        if memory(state).get("guided"):
            return self._planned(session, opening)
        return self._assistant(
            session,
            f"{opening} {question}".strip(),
            speech_parts=(opening, question),
            pause_between_parts_ms=120,
        )

    @staticmethod
    def _emergency_context(state: IntakeState, transcript: str) -> str:
        return " ".join(
            value for value in (
                state.description,
                state.affected_area,
                state.timing_summary,
                state.source_summary,
                state.safety_summary,
                transcript,
            ) if value
        )

    async def process(
        self,
        session: CallSession,
        transcript: str,
        *,
        confidence: float | None = None,
        language: str = "",
    ) -> VoiceReply:
        state = session.state
        transcript = clean(transcript, 4000)
        self.database.add_message(
            session.call_id,
            "caller",
            transcript,
            confidence=confidence,
            language=language,
        )
        session.no_input_count = 0
        info = memory(state)
        dialogue = info.setdefault("company_dialogue", {})
        use_guide = info.get("guided", False)
        first_turn = use_guide and not info.get("heard_turn")
        if use_guide and transcript:
            info["heard_turn"] = True
        if first_turn and state.stage == "issue" and guided.screening(transcript):
            info["screen_wait"] = True
            self._save(session)
            return VoiceReply(text="", wait_for_caller=True)
        if info.pop("screen_wait", False) and normalized(transcript) in {"hi", "hey", "hello", "hello there", "yes", "hi there"}:
            session.introduction_pending = False
            return self._planned(session, self.greeting())
        info.pop("wrapup_silence_cue", None)
        info.pop("hold_timeouts", None)
        parting = re.search(r"\b(?:goodbye|good by|bye)\b", normalized(transcript))
        if use_guide and not parting and state.stage in {"callback_offer", "callback_declined"}:
            parting = re.search(r"\b(?:all set|that (?:s|is) (?:it|all|everything)|nothing else)\b", normalized(transcript))
        goodbye = bool(parting) and closing_finished(transcript)
        if goodbye:
            info.pop("speech_fragments", None)
        if info.get("speech_fragments") and not unfinished_turn(transcript) and not hold_requested(transcript) and not identity_question(transcript):
            fragments = info.pop("speech_fragments")
            if normalized(transcript) not in {"no", "nope", "nothing else", "that s all", "that is all", "no thanks", "no that s all"}:
                # Reassemble before routing so "water is ... rising" retains
                # the same deterministic emergency decision as a single turn.
                transcript = clean(" ".join((*[part.rstrip(".\u2026- ") for part in fragments], transcript)), 4000)
        if state.stage == "done":
            # A caller may interrupt the farewell with a correction. The phone
            # driver keeps the channel open and this resumes message collection.
            resume = info.pop("farewell_from", "")
            state.stage = "issue" if info.pop("questions_only_complete", False) else resume or "anything_else"
            state.completed = False
            info.pop("finish_after_confirmation", None)
            info.pop("completion_pending", None)

        if identity_question(transcript):
            return self._planned(session, (IDENTITY + " " + self._current_question(state)).strip())

        if detect_flood_emergency(transcript, context=self._emergency_context(state, "")):
            state.urgency = "emergency"
            state.department = "emergency"
            state.description = clean(f"{state.description} Urgent update: {transcript}" if state.description else transcript, 4000)
            await self._notify(session, kind="emergency", partial=True)
            if self.settings.emergency_transfer_number:
                reply = self._assistant(
                    session,
                    "This sounds like an emergency. Please move away from the hazard. "
                    "I'm connecting you with Floodman's emergency contact now. "
                    "If anyone is in immediate danger, call 911.",
                )
                reply.transfer_number = self.settings.emergency_transfer_number
                return reply
            return self._assistant(
                session,
                f"This sounds urgent. If anyone is in immediate danger, call 911. {self._current_question(state)}".strip(),
            )

        if state.urgency != "emergency" and detect_emergency(transcript) and re.search(
            r"\b(?:electrical|sparks?|sparking|gas|sewage|collapse|collapsing|unsafe|danger)\b", transcript, re.I
        ):
            state.urgency = "emergency"
            state.description = clean(f"{state.description} Urgent update: {transcript}", 4000)
            await self._notify(session, kind="emergency", partial=True)
            return self._planned(session, "If anyone is in immediate danger, call 911. I'll flag this for the team. " + self._current_question(state))

        if use_guide and state.stage == "callback_offer" and not goodbye:
            offer = self._answer_offer(session, transcript)
            if offer:
                return offer
        if use_guide and (human_requested(transcript) or guided.person_request(transcript)):
            info["person_requested"] = True
            need_topic = not state.description and not classify_service(transcript)["service_key"] and not guided.general_message(transcript)
            state.description = clean(f"{state.description} {transcript}", 4000)
            capture_volunteered(state, transcript, expected=state.stage)
            if state.stage == "issue":
                info["kind"] = "property_message" if classify_service(transcript)["service_status"] == "supported" else "message"
            return self._offer_callback(session, guided.PERSON, need_topic=need_topic)
        if human_requested(transcript):
            if state.stage == "issue":
                info["kind"] = "message"
                state.description = transcript
                state.stage = "service_detail"
            return self._planned(session, "I can take a message and ask the team to call you back. " + self._current_question(state))

        if goodbye and state.stage not in {"anything_else", "additional_message"}:
            if state.stage == "issue" and not state.description and dialogue.get("turns"):
                info["questions_only_complete"] = True
            else:
                # Preserve partial intake for disconnect. If the caller speaks
                # over this farewell, resume the original question exactly.
                info["farewell_from"] = state.stage
            state.stage = "done"
            reply = self._planned(session, FAREWELL)
            reply.end_call = True
            return reply

        if hold_requested(transcript):
            info["hold_timeouts"] = 2
            if use_guide:
                self._save(session)
                return VoiceReply(text="", wait_for_caller=True)
            return self._planned(session, "Take your time.")
        if use_guide and state.stage == "callback_declined":
            if closing_finished(transcript):
                info["farewell_from"] = "callback_declined"
                state.stage = "done"
                reply = self._planned(session, FAREWELL)
                reply.end_call = True
                return reply
            state.stage = "issue"
            if guided.offer_reply(transcript) == "accept":
                return self._planned(session, "What else can I help with?")
        if use_guide and guided.callback_timing(transcript):
            hours = self.settings.callback_sla_hours
            window = "an hour" if hours == 1 else f"{hours} hours"
            if state.stage == "issue" and not state.description:
                info["kind"] = "message"
                return self._offer_callback(session, f"The callback window is {window}. Would you like to leave a message?", need_topic=True)
            text = f"The team follows up within {window}."
            if state.stage == "callback_offer":
                text += " " + guided.RECHECK
            elif state.stage == "anything_else":
                info["checking_answer"] = True
                text += " " + guided.WRAP[0]
            return self._planned(session, text)
        if use_guide and state.stage == "issue" and guided.still_waiting(transcript):
            info["kind"] = "message"
            state.description = transcript
            capture_volunteered(state, transcript)
            return self._offer_callback(session, guided.FOLLOW_UP, need_topic=True)
        if use_guide and state.stage == "issue" and guided.booking_request(transcript) and not company.estimate_wait(transcript):
            requested = classify_service(transcript)
            if requested["service_status"] != "unsupported":
                state.description = transcript
                state.service_key, state.service_status = requested["service_key"], requested["service_status"]
                capture_volunteered(state, transcript)
                return self._offer_callback(session, guided.BOOKING)
        if use_guide and state.stage == "issue" and guided.existing_visit(transcript):
            info["kind"] = "property_message"
            state.description = transcript
            capture_volunteered(state, transcript)
            return self._offer_callback(session, guided.SCHEDULE)
        if use_guide and state.stage == "issue" and (guided.general_message(transcript) or guided.message_only(transcript)):
            info["kind"] = "message"
            state.description = transcript
            capture_volunteered(state, transcript)
            return self._offer_callback(session, guided.MESSAGE, need_topic=guided.message_only(transcript))
        if use_guide and state.stage == "anything_else" and info.pop("checking_answer", False):
            decision = guided.offer_reply(transcript)
            if decision == "accept" or normalized(transcript) in {"that covers it", "yes that helps", "yes that covers it"}:
                return await self._finish_intake(session)
            if decision == "decline":
                state.stage = "additional_message"
                return self._planned(session, "What would you like me to clear up?")
        if gratitude(transcript) and state.stage not in {"anything_else", "additional_message"}:
            return self._planned(session, "You're welcome.")
        bank = self.knowledge.prepared_answers
        previous_id = dialogue.pop("faq_id", "")
        after_estimate = dialogue.pop("estimate_followup", False)
        wait_question = company.estimate_wait(transcript, followup=after_estimate)
        if after_estimate and company.estimate_request_followup(transcript):
            state.description = clean(f"{state.description} Caller requested an estimate.", 4000)
            if state.stage == "issue":
                info["asked"].append("service_detail")
                state.stage = "service_detail"
                return self._planned(session, "Of course. What would you like us to take a look at?")
            # Keep an existing intake in place. A request for an estimate can
            # never confirm a pending contact or authorize an appointment.
            return self._planned(session, "I'll include the request for an estimate in your message.")
        town_retry = dialogue.pop("town_retry", False)
        prepared = bank.match(transcript, topic=dialogue.get("topic", ""), description=state.description,
                              previous_id=previous_id)
        previous = bank.by_id.get(previous_id)
        invited_town = previous and bank.topic_for(previous) == "service_area"
        coverage = None if prepared else self.business.coverage_lookup(
            transcript, following_area=dialogue.get("topic") == "service_area", retry=town_retry,
            allow_bare_city=bool((invited_town or town_retry) and state.stage == "issue" and not state.description
                                 and not closing_finished(transcript) and not unfinished_turn(transcript)),
        )
        area_answer = coverage.message if coverage else ""
        question_like = bool(prepared or area_answer or wait_question) or self._question_like(transcript) or company.is_question(transcript, has_topic=bool(dialogue))
        if contact_side_detail(transcript, state.stage) and not question_like and not normalize_confirmation(transcript):
            # A caller can continue their story while a contact question is
            # pending. Their words are notes, never a guessed contact value.
            state.description = clean(f"{state.description} Additional detail: {transcript}", 4000)
            capture_volunteered(state, transcript, expected=state.stage)
            opening = company.supportive_opening(transcript)
            if opening and len(transcript.split()) <= 12:
                return self._planned(session, opening + "Take your time. I'm listening.")
            return self._planned(session, (opening or "Thanks for explaining that. ") + self._current_question(state))
        if normalized(transcript) in {"okay", "ok", "all right", "alright", "right"} and not state.stage.startswith("confirm_"):
            self._save(session)
            return VoiceReply(text="", wait_for_caller=True)
        if state.stage == "issue" and not state.description and info.get("company_dialogue", {}).get("turns"):
            if closing_finished(transcript) and normalized(transcript) not in {"no", "nope", "none", "no thanks", "thanks", "thank you"}:
                info["questions_only_complete"] = True
                state.stage = "done"
                reply = self._planned(session, "You're welcome. " + FAREWELL)
                reply.end_call = True
                return reply
            if normalized(transcript) in {"thanks", "thank you", "okay thanks"}:
                return self._planned(session, "You're welcome.")
        if normalized(transcript) in {"can i ask a question", "can i ask you a question", "may i ask a question", "i have a question", "can i ask about the company"}:
            return self._planned(session, "Of course. What would you like to know?")
        if state.stage == "issue" and normalized(transcript) in {"can you help", "can you help me", "i need help"}:
            return self._planned(session, "Of course. What's happening?")
        if state.stage == "issue" and normalized(transcript) in {"hi", "hello", "hey", "good morning", "good afternoon", "yes", "yes ok", "yes okay", "i m here", "i am here"}:
            return self._planned(session, "Hi. What can I help you with?")
        if unfinished_turn(transcript):
            if normalized(transcript) and normalized(transcript) not in {"um", "uh", "erm", "hmm", "oh", "well", "so", "let me think"}:
                fragments = info.setdefault("speech_fragments", [])
                fragments.append(transcript)
                info["speech_fragments"] = fragments[-8:]
            self._save(session)
            return VoiceReply(text="", wait_for_caller=True)
        if use_guide and state.stage == "message_topic" and not question_like:
            return self._message_topic(session, transcript)
        if use_guide and state.stage == "callback_offer" and not question_like:
            if not info.get("offer_repeated"):
                info["offer_repeated"] = True
                if not declined(transcript):
                    state.description = clean(f"{state.description} {transcript}", 4000)
                    capture_volunteered(state, transcript)
                return self._planned(session, guided.RECHECK)
            state.stage = "callback_declined"
            return self._planned(session, guided.DECLINED)
        if state.stage in {"anything_else", "additional_message"}:
            info.update(wrapup_asked=True, wrapup_followup=True)
        if state.stage in {"anything_else", "additional_message"} and closing_finished(transcript):
            return await self._finish_intake(session)
        if state.stage.removeprefix("confirm_") in {"name", "last_name", "phone", "address", "email"}:
            info["contact_started"] = True
        kind = request_kind(transcript)
        if kind != "service" and not info.get("contact_started"):
            info["kind"] = kind

        repeat_requested = normalized(transcript) in {"what was that", "say that again", "could you repeat that", "i didn t hear you", "i can t hear you"}
        spell_email = normalized(transcript) in {
            "spell it", "spell it out", "spell that", "spell that out", "please spell it", "please spell it out",
            "can you spell it", "can you spell it out", "could you spell it", "could you spell that out",
            "can you spell the email", "can you spell the email out", "spell the email", "spell the email out",
        }
        spelling_requested = state.stage == "confirm_email" and spell_email
        repeat_requested = repeat_requested or spelling_requested
        spell_email = True
        if state.stage != "confirm_email" and repeat_requested:
            if state.stage == "issue" and dialogue.get("turns"):
                return self._planned(session, dialogue["turns"][-1]["answer"])
            return self._planned(session, self._current_question(state) or "Go ahead, I'm listening.")
        before_contacts = tuple(getattr(state, field) for field in ("name", "phone", "address", "email"))
        question_like = question_like and not spelling_requested
        intake_request = not wait_question and self._starts_intake(transcript) and bool(re.search(
            r"\b(?:i need|i want|i d like|i would like|please arrange|can i get|can you arrange|can i talk to (?:someone|somebody)|can i speak to (?:someone|somebody))\b", normalized(transcript)))
        if not question_like or intake_request:
            capture_volunteered(state, transcript, expected=state.stage)
        if state.address and not state.service_area_city:
            area = self.business.service_area(state.address)
            state.service_area_status, state.service_area_city = area.status, area.city
        if state.stage in {"anything_else", "additional_message"} and before_contacts != tuple(getattr(state, field) for field in ("name", "phone", "address", "email")):
            info["finish_after_confirmation"] = True
            return self._next_reply(session)

        field = state.stage.removeprefix("confirm_")
        negative_confirmation = state.stage.startswith("confirm_") and normalized(transcript) in {
            "no", "nope", "nah", "none", "not sure", "i don t know", "i do not know",
        }
        if field in {"name", "phone", "address", "email"} and declined(transcript) and not negative_confirmation and not question_like:
            if use_guide and field == "address" and info.pop("address_part", None) and state.address:
                # Declining a missing ZIP or house number does not erase the
                # street the caller already supplied. Leave it unconfirmed.
                state.metadata["unconfirmed_address"] = state.address
                state.confirmations["address"] = "unavailable"
                return self._next_reply(session, prefix="I'll keep the part you gave me. ")
            if field == "email":
                if state.email:
                    state.metadata["unconfirmed_email"] = state.email
                state.email = ""
                state.email_status = "declined"
            if field not in info["declined"]:
                info["declined"].append(field)
            return self._next_reply(session)

        # Answer from deterministic business rules first, then approved local
        # knowledge. Neither path can perform protected business actions.
        eligible = question_like and not (state.stage == "issue" and kind != "service")
        service = classify_service(transcript)
        unsupported_question = service["service_status"] == "unsupported"
        answer = (prepared.answer if prepared else area_answer) if eligible else ""
        if use_guide and eligible and service["service_key"] == "roofing":
            # A price or timing question about roofing isn't an offer of an
            # inspection. This also applies during a different service intake.
            prepared = None
            answer = guided.ROOFING_NOTICE
        if eligible and wait_question and not unsupported_question and not answer:
            answer = estimate_availability(
                self.settings.callback_sla_hours,
                has_callback=bool(state.phone and state.confirmations.get("phone") == state.phone),
            )
        if eligible and not answer and (unsupported_question or company.policy_question(transcript) or not company.needs_detail(transcript)):
            answer = self.business.direct_answer(transcript)
        if eligible and not answer:
            answer = self.knowledge.direct_answer(transcript)
        query = company.search_query(transcript, dialogue, state.description)
        documents = self.knowledge.search(query, top_k=3, max_chars=3600) if eligible and not answer else []
        if eligible and not answer:
            answer = self.knowledge.conversation_answer(query, intent_query=transcript, documents=documents)
        source = "approved_faq" if answer and prepared else "approved_rules" if answer else "unavailable"
        if eligible and not answer:
            context = self.knowledge.answer_context(query, documents, intent_query=transcript)
            if context:
                contextual = getattr(self.llm, "answer_in_conversation", None)
                if contextual is not None:
                    new_topic = bool(service["service_key"])
                    recent = {} if new_topic else dialogue
                    # Only carry forward an answer still present in the approved
                    # library. Never feed a generated reply back as a company fact.
                    last_answer = previous.answer if previous and not new_topic else ""
                    history = company.context_summary(recent, state.description, approved_reply=last_answer)
                    answer = await contextual(transcript, context, history)
                else:
                    answer = await self.llm.answer(transcript, context)
                source = {"xai-grok": "xai_model", "grok-account": "grok_account"}.get(
                    getattr(self.llm, "provider_name", ""), "local_model") if answer else "unavailable"
            if not answer and company.process_question(transcript) and not unsupported_question:
                fallback_service = service["service_key"]
                if not fallback_service and re.search(r"\bbasements?\b", normalized(transcript)):
                    fallback_service = "basement_waterproofing"
                prepared = bank.process_answer(fallback_service)
                if prepared:
                    answer, source = prepared.answer, "approved_faq"
        if answer:
            topic = service["service_key"] or (documents[0].category if documents else "")
            if prepared:
                topic = bank.topic_for(prepared)
            elif area_answer:
                topic = "service_area"
            company.remember(dialogue, transcript, answer, topic)
            if not unsupported_question and (wait_question or company.estimate_inquiry(transcript) or (
                prepared and prepared.id == "company-free-inspection"
            )):
                dialogue["estimate_followup"] = True
            if coverage and coverage.status == "repeat_town":
                dialogue["town_retry"] = True
            emit_current("company_answer", reason=source, stage=state.stage)
            if prepared:
                dialogue["faq_id"] = prepared.id
                emit_current("company_faq", reason=prepared.id, stage=state.stage)
            if use_guide and state.stage in {"anything_else", "additional_message"}:
                state.stage = "anything_else"
                if not answer.endswith("?"):
                    info["checking_answer"] = True
                    count = info.get("answered_at_close", 0)
                    info["answered_at_close"] = count + 1
                    return self._planned(session, answer + " " + guided.WRAP[count % len(guided.WRAP)])
            if use_guide and state.stage == "callback_offer":
                return self._planned(session, answer if answer.endswith("?") else answer + " " + guided.RECHECK)
            if use_guide and state.stage == "issue" and wait_question and not unsupported_question:
                info["estimate_offer"] = True
                return self._offer_callback(session, answer + " Would you like to do that?")
            if use_guide and state.stage == "issue" and unsupported_question:
                state.description = transcript
                state.service_key, state.service_status = service["service_key"], "unsupported"
                state.unsupported_notice_spoken = True
                if service["service_key"] == "roofing":
                    return self._offer_callback(session, guided.ROOFING)
                return self._offer_callback(session, "We don't offer that service. Would you like me to take a message anyway?")
            if state.stage == "issue" and intake_request:
                state.description = transcript
                state.service_status = service["service_status"]
                state.service_key = service["service_key"]
                capture_volunteered(state, transcript)
                self._clear_interrupted_prompt(session)
                return self._next_reply(session, prefix=answer + " ")
            self._clear_interrupted_prompt(session)
            return self._planned(session, company.supportive_opening(transcript) + answer)

        if eligible and not repeat_requested and not intake_request and company.question_words(transcript):
            emit_current("company_answer", reason="unavailable", stage=state.stage)
            answer = company.missing_answer(transcript)
            company.remember(dialogue, transcript, answer)
            if use_guide and state.stage == "issue" and "take a message" in answer:
                info["kind"] = "message"
                state.description = transcript
                return self._offer_callback(session, "I don't have that detail here. Would you like a callback about it?")
            return self._planned(session, answer)

        if state.stage == "anything_else":
            closing = normalized(transcript)
            if closing in {"yes", "yeah", "yep", "sure"}:
                state.stage = "additional_message"
                return self._planned(session, QUESTIONS["additional_message"])
            state.description = clean(f"{state.description} Additional message: {transcript}", 4000)
            return self._acknowledge_extra(session, transcript)
        if state.stage == "additional_message":
            state.description = clean(f"{state.description} Additional message: {transcript}", 4000)
            state.stage = "anything_else"
            return self._acknowledge_extra(session, transcript)

        recovered = self._recover_interrupted_prompt(session, transcript)
        if recovered is not None:
            return recovered

        if state.stage == "issue":
            state.description = transcript
            state.service_status = service["service_status"]
            state.service_key = service["service_key"]
            capture_volunteered(state, transcript)
            prefix = ""
            if state.service_status == "unsupported":
                state.unsupported_notice_spoken = True
                if use_guide:
                    if state.service_key == "roofing":
                        return self._offer_callback(session, guided.ROOFING)
                    return self._offer_callback(session, "We don't offer that service. Would you like me to take a message anyway?")
                prefix = "That is not a service Floodman offers, but I will still send the details to the team. "
            elif company.incoming_water(transcript):
                water = bank.by_id.get("water-service")
                if water:
                    prefix = water.answer + " "
            prefix = company.supportive_opening(transcript) + prefix
            return self._next_reply(session, prefix=prefix)

        if state.stage == "property_context":
            state.property_context = classify_property_context(transcript)
            return self._next_reply(session)

        if state.stage in DETAIL_STAGES:
            if state.stage not in info["asked"]:
                info["asked"].append(state.stage)
            if state.stage == "water_condition":
                info["water_condition"] = transcript
                state.affected_area = clean(f"{state.affected_area}; {transcript}", 1000).strip("; ")
            elif state.stage == "service_detail":
                state.description = clean(f"{state.description} {transcript}", 4000)
                service = classify_service(state.description)
                state.service_status, state.service_key = service["service_status"], service["service_key"]
            else:
                setattr(state, state.stage, transcript)
            return self._next_reply(session)

        if state.stage == "name":
            if use_guide and guided.offer_reply(transcript) == "accept":
                return self._planned(session, "What name should I put on the message?")
            state.name = name_answer(transcript)
            if not state.name:
                return self._assistant(session, collection_question(state))
            return self._name_reply(session)

        if state.stage == "last_name":
            surname = "" if declined(transcript) else last_name_answer(transcript)
            if surname and normalized(surname) != normalized(state.name):
                state.name = surname if normalized(surname).startswith(normalized(state.name) + " ") else clean(f"{state.name} {surname}", 120)
            else:
                info["last_name_unavailable"] = True
            return self._name_reply(session)

        if state.stage == "confirm_name":
            decision = normalize_confirmation(transcript)
            if decision == "yes":
                state.confirmations["name"] = state.name
                return await self._after_confirmation(session)
            if decision == "no":
                info["name_correction"] = True
                replacement = re.sub(r"^no[,\s]+(?:(?:it is|it's|my name is)\s+)?", "", transcript, flags=re.I)
                if replacement != transcript and re.fullmatch(r"[A-Za-z][A-Za-z' -]{0,119}[.!]?", replacement) and not declined(replacement):
                    state.name = normalize_name(replacement)
                    return self._name_reply(session)
                state.stage = "name"
                state.name = ""
                return self._planned(session, "Could you say your full name again?")
            if declined(transcript):
                info["declined"].append("name")
                return self._next_reply(session)
            attempts = info.setdefault("confirmation_attempts", {})
            attempts["name"] = attempts.get("name", 0) + 1
            return self._unavailable_contact(session, "name") if attempts["name"] >= 2 else self._confirmation(session, "name")

        if state.stage == "email":
            if self._email_declined(transcript):
                state.email = ""
                state.email_status = "declined"
                state.metadata.pop("email_fragments", None)
                state.metadata.pop("email_capture_attempts", None)
            else:
                fragments = [str(value) for value in state.metadata.get("email_fragments", []) if str(value).strip()]
                state.email = self._capture_email(state, transcript)
                if not state.email:
                    fragments.append(transcript)
                    state.metadata["email_fragments"] = fragments[-4:]
                    attempts = int(state.metadata.get("email_capture_attempts") or 0) + 1
                    state.metadata["email_capture_attempts"] = attempts
                    if attempts >= self.EMAIL_CAPTURE_ATTEMPT_LIMIT:
                        state.metadata["unconfirmed_email_fragments"] = fragments[-4:]
                        return self._advance_after_unavailable_email(
                            session,
                            "I'm having trouble hearing the email clearly, so I'll have the team confirm it by phone.",
                        )
                    return self._assistant(
                        session,
                        "I only caught part of that email. Please continue from where you left off, including at and the domain.",
                    )
                state.metadata.pop("email_fragments", None)
                state.metadata.pop("email_capture_attempts", None)
                state.email_status = "provided"
            state.stage = "confirm_email"
            return self._confirmation(session, "email")

        if state.stage == "confirm_email":
            decision = normalize_confirmation(transcript)
            if decision == "yes":
                state.confirmations["email"] = state.email or state.email_status
                state.metadata.pop("email_confirmation_attempts", None)
                return await self._after_confirmation(session)
            replacement = normalize_email(transcript)
            if replacement:
                state.email = replacement
                state.email_status = "provided"
                state.metadata.pop("email_fragments", None)
                state.metadata.pop("email_capture_attempts", None)
                state.metadata.pop("email_confirmation_attempts", None)
                return self._confirmation(session, "email")
            if decision == "no":
                state.stage = "email"
                state.email = ""
                state.email_status = ""
                state.metadata.pop("email_fragments", None)
                state.metadata.pop("email_capture_attempts", None)
                state.metadata.pop("email_confirmation_attempts", None)
                return self._assistant(session, "What's the correct email?")
            attempts = int(state.metadata.get("email_confirmation_attempts") or 0) + 1
            state.metadata["email_confirmation_attempts"] = attempts
            if attempts >= self.EMAIL_CONFIRMATION_ATTEMPT_LIMIT:
                if state.email:
                    state.metadata["unconfirmed_email"] = state.email
                return self._advance_after_unavailable_email(
                    session,
                    "I couldn't confirm that email, so I'll have the team verify it by phone.",
                )
            return self._confirmation(session, "email", spell_email=spell_email)

        if state.stage == "phone":
            state.phone = (guided.spoken_callback(transcript) if use_guide else "") or phone_answer(transcript)
            if not state.phone:
                return self._retry_contact(session, "phone", "Could you say the callback number again, including the area code?")
            state.stage = "confirm_phone"
            return self._confirmation(session, "phone")

        if state.stage == "confirm_phone":
            decision = normalize_confirmation(transcript)
            replacement = (guided.spoken_callback(transcript) if use_guide else "") or normalize_phone(transcript)
            if decision == "yes" and not (use_guide and replacement and replacement != state.phone):
                state.confirmations["phone"] = state.phone
                return await self._after_confirmation(session)
            if replacement:
                state.phone = replacement
                return self._confirmation(session, "phone")
            if decision == "no":
                state.stage = "phone"
                state.phone = ""
                return self._assistant(session, "What's the correct callback number?")
            attempts = info.setdefault("confirmation_attempts", {})
            attempts["phone"] = attempts.get("phone", 0) + 1
            return self._unavailable_contact(session, "phone") if attempts["phone"] >= 2 else self._confirmation(session, "phone")

        if state.stage == "address":
            candidate = address_answer(transcript)
            part = info.pop("address_part", "")
            if part:
                completed = guided.complete_address_part(state.address, part, transcript)
                if completed:
                    candidate = completed
                elif not re.match(r"^\d+\s+[a-zA-Z]", candidate):
                    candidate = state.address
            if use_guide and not re.search(r"\d", candidate) and re.search(
                r"\b(?:street|st|rd|road|avenue|ave|lane|ln|drive|dr|court|ct|blvd|way)\b", normalized(candidate)
            ):
                state.address = candidate
                state.stage = "confirm_address"
                return self._confirmation(session, "address")
            if not re.search(r"\d", candidate):
                return self._retry_contact(session, "address", "Could you give me the street address?")
            state.address = candidate
            area = self.business.service_area(state.address)
            state.service_area_status = area.status
            state.service_area_city = area.city
            state.stage = "confirm_address"
            return self._confirmation(session, "address")

        if state.stage == "confirm_address":
            decision = normalize_confirmation(transcript)
            replacement = address_answer(transcript)
            if re.match(r"\d", replacement) and replacement != state.address:
                state.address = clean(replacement, 500)
                state.confirmations.pop("address", None)
                area = self.business.service_area(state.address)
                state.service_area_status, state.service_area_city = area.status, area.city
                return self._confirmation(session, "address")
            if decision == "yes":
                state.confirmations["address"] = state.address
                return await self._after_confirmation(session)
            if decision == "no":
                state.metadata["rejected_address"] = state.address
                corrections = info.setdefault("correction_attempts", {})
                corrections["address"] = corrections.get("address", 0) + 1
                if corrections["address"] >= 2:
                    return self._unavailable_contact(session, "address")
                state.stage = "address"
                state.address = ""
                info.pop("address_parts_asked", None)
                info.pop("address_part", None)
                state.confirmations.pop("address", None)
                state.service_area_status, state.service_area_city = "unknown", ""
                return self._assistant(session, "Let's get that right. Please repeat the service address.")
            attempts = info.setdefault("confirmation_attempts", {})
            attempts["address"] = attempts.get("address", 0) + 1
            return self._unavailable_contact(session, "address") if attempts["address"] >= 2 else self._confirmation(session, "address")

        state.stage = "issue"
        return self._assistant(session, collection_question(state))

    async def _notify(self, session: CallSession, *, kind: str, partial: bool) -> None:
        self._save(session)
        try:
            count = await self.notifier.send(session.call_id, session.state, kind=kind, partial=partial)
        except Exception:
            # Notification integrations are deliberately fail-open. The intake is
            # already local, so an email/SMS/push outage must never turn a
            # successful caller conversation into Asterisk's technical fallback.
            logger.exception("Unable to queue team notification for call %s", session.state.call_uuid)
            self.database.save_intake(session.call_id, session.state, "delivery_error")
            return
        session.notification_sent = session.notification_sent or count > 0
        self.database.save_intake(session.call_id, session.state, "queued" if count else "not_configured_or_duplicate")

    async def no_input(self, session: CallSession) -> VoiceReply:
        if session.state.stage == "done":
            reply = self._planned(session, "Thanks for calling Floodman. Goodbye.")
            reply.end_call = True
            return reply
        info = memory(session.state)
        if session.introduction_pending:
            session.introduction_pending = False
            return self._planned(session, self.greeting())
        if info.get("speech_fragments") and session.no_input_count == 0:
            session.no_input_count = 1
            return self._planned(session, "Go ahead, I'm listening.")
        if info.get("hold_timeouts", 0) > 0:
            info["hold_timeouts"] -= 1
            self._save(session)
            return VoiceReply(text="", wait_for_caller=True)
        if info.get("wrapup_followup") and not info.get("speech_fragments") and session.state.stage in {"anything_else", "additional_message"}:
            if not info.get("wrapup_silence_cue"):
                info["wrapup_silence_cue"] = True
                return self._planned(session, "Your message is ready for the team. Take your time if there's something you'd like to clarify.")
            return await self._finish_intake(session)
        session.no_input_count += 1
        if session.no_input_count == 1:
            if info.get("guided"):
                question = self._current_question(session.state)
                if question:
                    return self._planned(session, question)
            return self._planned(session, "Are you still there? I can wait a moment.")
        if session.no_input_count == 2:
            return self._planned(session, "I'm still here. Say hello when you're ready.")
        await self._notify(session, kind="partial_no_input", partial=True)
        reply = self._assistant(session, "I'm still not hearing you, so I'll send the information I have to the team. Please call back when you're ready. Goodbye.")
        reply.end_call = True
        return reply

    async def disconnect(self, session: CallSession, outcome: str = "caller_hangup") -> None:
        await self.finalize_completion(session)
        if not call_completed(session) and not session.notification_sent:
            await self._notify(session, kind="partial_hangup", partial=True)
        self.database.finish_call(session.call_id, outcome)
        if self.briefings is not None:
            try:
                self.briefings.queue(session.call_id)
            except Exception as exc:
                logger.warning("Unable to queue post-call briefing: %s", type(exc).__name__)
        if self.suite_bridge is not None:
            event_type = "call-failed" if outcome == "error" else "call-ended"
            failure_reason = "Voice processing failed; local partial intake retained" if event_type == "call-failed" else ""
            self.suite_bridge.queue(
                session.call_id,
                session.state,
                event_type,
                failure_reason=failure_reason,
            )
