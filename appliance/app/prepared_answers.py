"""Approved, editable answers for common caller phrasings; no business actions."""
from __future__ import annotations

import hashlib
import logging
import re
from collections import Counter, defaultdict
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.company_conversation import safe_answer
from app.intake import classify_service, normalized

logger = logging.getLogger(__name__)
SERVICES = Literal["", "water_damage_restoration", "basement_waterproofing", "foundation_repair",
                   "crawl_space_encapsulation", "mold_remediation", "sump_pump_and_drainage"]
CATEGORIES = {"water_damage": "water_damage_restoration", "waterproofing": "basement_waterproofing",
              "foundation": "foundation_repair", "crawl_space": "crawl_space_encapsulation",
              "mold": "mold_remediation", "sump_drainage": "sump_pump_and_drainage"}


def source_digest(body: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", body).strip().encode("utf-8")).hexdigest()


def wording(text: str) -> str:
    """Allow social framing and spelling variants, retaining meaning and negation."""
    words = normalized(text)
    words = re.sub(r"\byou (?:guys?|guise|folks)\b|\by all\b", "you", words)
    words = re.sub(r"\bmould\b", "mold", words)
    words = re.sub(r"\bcrawlspace(s?)\b", r"crawl space\1", words)
    words = re.sub(r"^(?:(?:oh|well|um|uh|hey|hello|hi|okay|ok|so|and|also|but|please|thanks|thank you) )+", "", words)
    words = re.sub(r"^i (?:(?:was|am|m) )?(?:just )?(?:wondering|curious|wondered|wanted to (?:ask|know)) (?:if |whether )?", "", words)
    words = re.sub(r"^(?:can|could|would) you (?:please )?tell me (?:a (?:little|bit) (?:bit )?)?(?:more )?about ", "tell me about ", words)
    words = re.sub(r"^(?:can|could|would) you (?:please )?tell me (what|how|where|when|who|why) ", r"\1 ", words)
    words = re.sub(r"^(?:does flood ?man|do you folks) ", "do you ", words)
    words = re.sub(r"^(?:how|and what) about ", "what about ", words)
    words = re.sub(r"\bflood man\b", "floodman", words)
    words = re.sub(r"\bwater proofing\b", "waterproofing", words)
    words = re.sub(r" (?:please|thanks|thank you)$", "", words)
    # A spoken introduction often leaves an indirect question behind.
    if re.fullmatch(r"(?:tell me )?what (?:(?:all|exactly) )?(?:(?:do|are) )?you (?:actually |exactly |all |gods )?do(?: exactly)?", words):
        return "what do you do"
    if re.fullmatch(r"(?:tell me )?what (?:kind of |type of )?services (?:do )?you (?:do|provide|offer|have)", words):
        return "what services do you offer"
    if re.fullmatch(r"(?:tell me )?what (?:kind|type) of work (?:do )?you do", words):
        return "what kind of work do you do"
    if re.fullmatch(r"how much (?:is|are|for) (?:(?:a|an|the|your) )?(?:estimates?|inspections?|consultations?)", words):
        return "are your estimates free"
    if re.fullmatch(r"(?:do|can|could) you (?:fix|repair) (?:a )?cracks? in (?:(?:a|my|the|our) )?foundations?(?: walls?)?", words):
        return "do you fix foundation cracks"
    return words


# Only a whole service name in a simple question can borrow a reviewed
# description. Don't reduce requests about specific repairs, cost or safety
# to the name of a service that happens to occur in the sentence.
SERVICE_SUBJECTS = {
    "water_damage_restoration": ("water damage", "water damage restoration", "water mitigation", "flood cleanup", "water extraction"),
    "basement_waterproofing": ("basement waterproofing", "waterproofing", "wet basements", "leaky basements", "basement leaks"),
    "foundation_repair": ("foundation repair", "foundation repairs", "foundations", "foundation cracks", "bowing walls",
                          "a cracked foundation", "a foundation crack", "a crack in the foundation", "cracks in the foundation"),
    "crawl_space_encapsulation": ("crawl spaces", "a crawl space", "crawl space", "crawl space encapsulation", "encapsulation"),
    "mold_remediation": ("mold", "mold removal", "mold remediation", "mold cleanup"),
    "sump_pump_and_drainage": ("drainage", "sump pumps", "sump pump", "sump pump problems", "sump pumps and drainage"),
}

MORE_DETAIL = {
    "company-services": "company-background",
    "company-background": "company-inspection-visit",
    "water-process": "water-moisture-checks",
    "basement-inspection": "basement-causes",
    "foundation-process": "foundation-inspection-details",
    "crawl-process": "crawl-moisture-odor",
    "mold-process": "mold-moisture",
    "drainage-process": "sump-service",
}


def service_subject(words: str) -> str:
    match = re.fullmatch(
        r"(?:tell me (?:more )?about|what (?:about|is|s|can you do for)|explain|how do you (?:handle|deal with)|"
        r"(?:do|can|could|would) you (?:do|offer|provide|handle|take care of|work on|deal with|help (?:me )?with)) (.+?)(?: too| as well)?",
        words,
    )
    if not match:
        return ""
    return next((key for key, names in SERVICE_SUBJECTS.items() if match[1] in names), "")


class PreparedAnswer(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    id: str = Field(pattern=r"^[a-z][a-z0-9-]{1,79}$")
    service: SERVICES = ""
    source: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,79}\.md$")
    source_sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    questions: list[str] = Field(min_length=1, max_length=12)
    followups: list[str] = Field(default_factory=list, max_length=8)
    answer: str = Field(min_length=10, max_length=600)

    @field_validator("questions", "followups")
    @classmethod
    def valid_phrasings(cls, values):
        if any(not wording(value) or len(value) > 320 for value in values):
            raise ValueError("Invalid question phrasing")
        return values

    @field_validator("answer")
    @classmethod
    def valid_answer(cls, value):
        if not safe_answer(value) or "?" in value:
            raise ValueError("A prepared answer must not perform actions or ask intake questions")
        return value.strip()


class PreparedAnswers:
    def __init__(self, documents):
        sources = defaultdict(list)
        for document in documents:
            if document.category != "prepared_answers":
                sources[document.path.name].append(document)
        records = []
        self.invalid_entries = 0
        for document in documents:
            if document.category != "prepared_answers":
                continue
            if len(document.body) > 64000:
                self.invalid_entries += 1
                continue
            sections = re.split(r"(?m)^## [^\n]+\n", document.body)[1:]
            for section in sections[:80]:
                try:
                    entry = PreparedAnswer.model_validate(yaml.safe_load(section))
                    source = sources.get(entry.source, [])
                    if len(source) != 1 or source_digest(source[0].body) != entry.source_sha256:
                        self.invalid_entries += 1
                        continue
                    records.append(entry)
                except (yaml.YAMLError, ValidationError, ValueError, TypeError):
                    self.invalid_entries += 1
        counts = Counter(entry.id for entry in records)
        self.entries = tuple(entry for entry in records if counts[entry.id] == 1)
        self.by_id = {entry.id: entry for entry in self.entries}
        self.categories = {entry.source: sources[entry.source][0].category for entry in self.entries}
        self.questions = defaultdict(list)
        self.followups = defaultdict(list)
        for entry in self.entries:
            for phrase in set(map(wording, entry.questions)):
                self.questions[phrase].append(entry)
            for phrase in set(map(wording, entry.followups)):
                self.followups[phrase].append(entry)
        if self.invalid_entries:
            logger.warning("Prepared company answers skipped %d invalid or stale entries", self.invalid_entries)

    def match(self, text: str, *, topic: str = "", description: str = "", previous_id: str = "") -> PreparedAnswer | None:
        key = wording(text)
        # No fuzzy token similarity: cost, negation, guarantees and health
        # questions must not borrow a reassuring answer to a different question.
        direct = self.questions.get(key, [])
        if direct:
            return direct[0] if len(direct) == 1 else None
        if previous_id in MORE_DETAIL and key in {"tell me more", "can you tell me more", "tell me more about that", "what else"}:
            return self.by_id.get(MORE_DETAIL[previous_id])
        if re.fullmatch(
            r"(?:what (?:can you do for|about)|(?:can|do|could) you (?:help (?:me )?with|fix|handle)) "
            r"(?:a|my|our|the) basement (?:that )?(?:leaks|gets wet|gets damp|takes on water) "
            r"(?:after (?:heavy )?rain|(?:when|whenever|every time) it rains)", key,
        ):
            return self.by_id.get("basement-rain")
        subject = service_subject(key)
        if subject:
            return self.process_answer(subject)
        service = classify_service(text).get("service_key", "")
        if not service:
            service = CATEGORIES.get(topic, topic) if topic in CATEGORIES or topic in CATEGORIES.values() else ""
        if not service:
            service = classify_service(description).get("service_key", "")
        if service and key in {"how does that work", "how do you do that", "can you explain that", "what s involved",
                               "what does that involve", "what is involved", "what do you do for that", "how is that done",
                               "tell me more", "can you tell me more", "tell me more about that", "tell me about that"}:
            return self.process_answer(service)
        followups = [entry for entry in self.followups.get(key, []) if not entry.service or (service and entry.service == service)]
        return followups[0] if len(followups) == 1 else None

    def topic_for(self, entry: PreparedAnswer) -> str:
        if entry.service:
            return entry.service
        if entry.id in {"company-services", "company-background"}:
            return "company"
        return "service_area" if self.categories.get(entry.source) == "service_area" else ""

    def process_answer(self, service: str) -> PreparedAnswer | None:
        if not service:
            return None
        matches = [e for e in self.followups.get("how does it work", ()) if e.service == service]
        return matches[0] if len(matches) == 1 else None
