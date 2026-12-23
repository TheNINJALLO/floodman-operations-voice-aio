from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from app.intake import SUPPORTED_ALIASES, UNSUPPORTED_ALIASES, classify_service, normalized, phrase_match
from app.company_conversation import estimate_inquiry, policy_question
from app.prepared_answers import wording

SERVICE_NAMES = {
    "water_damage_restoration": "water-damage restoration",
    "mold_remediation": "mold remediation",
    "foundation_repair": "foundation repair",
    "basement_waterproofing": "basement waterproofing",
    "crawl_space_encapsulation": "crawl-space encapsulation",
    "sump_pump_and_drainage": "sump-pump and drainage services",
}


@dataclass(slots=True)
class ServiceAreaResult:
    status: str
    city: str
    message: str


class BusinessDirectory:
    def __init__(self, service_area_path: Path):
        self.path = service_area_path
        self.cities: set[str] = set()
        self.reload()

    def reload(self) -> None:
        if self.path.exists():
            raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
            cities = raw.get("cities") or []
            self.cities = {str(city).strip().lower() for city in cities if str(city).strip()}

    def configuration(self) -> dict[str, Any]:
        raw = yaml.safe_load(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        value = raw or {}
        return {
            "state": str(value.get("state") or ""),
            "description": str(value.get("description") or ""),
            "cities": sorted({str(city).strip() for city in value.get("cities") or [] if str(city).strip()}),
        }

    def save_configuration(self, state: str, description: str, cities: list[str]) -> None:
        cleaned = sorted({str(city).strip()[:100] for city in cities if str(city).strip()}, key=str.casefold)
        if not cleaned:
            raise ValueError("At least one service city is required.")
        value = {
            "state": str(state or "").strip()[:100],
            "description": str(description or "").strip()[:1000],
            "cities": cleaned,
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(".tmp")
        temporary.write_text(yaml.safe_dump(value, sort_keys=False, allow_unicode=True), encoding="utf-8")
        temporary.replace(self.path)
        self.reload()

    def service_area(self, address_or_city: str) -> ServiceAreaResult:
        text = normalized(address_or_city)
        matches = [city for city in self.cities if re.search(rf"(?:^| ){re.escape(normalized(city))}(?:$| )", text)]
        if matches:
            city = max(matches, key=len).title()
            return ServiceAreaResult("published", city, f"{city} is in Floodman's published service area. Final property and project eligibility still needs confirmation.")
        return ServiceAreaResult("manual_confirmation", "", "That location is not in my approved city list yet. I will include the full address so the team can confirm service availability.")

    def coverage_lookup(self, query: str, *, following_area: bool = False, allow_bare_city: bool = False,
                        retry: bool = False) -> ServiceAreaResult | None:
        """Check explicit town questions against the live list, never a substring or model guess."""
        words = wording(query)
        match = re.fullmatch(
            r"(?:(?:do|can|will|would) you (?:serve|service|cover|work in|go to|come (?:out )?to|travel to)|"
            r"are you available in|are you in) (.+)", words,
        )
        if not match and following_area:
            match = re.fullmatch(r"what about (.+)", words)
            if not match and allow_bare_city:
                match = re.fullmatch(r"(?:i m in|i live in|we re in|it s in|the town is) (.+)", words)
        if not match and not (following_area and allow_bare_city):
            return None
        place = match[1] if match else words
        place = re.sub(r"^(?:the (?:town|city) of )", "", place)
        place = re.sub(r" (?:too|as well)$", "", place)
        place = re.sub(r" (?:mi|michigan)$", "", place)
        city = next((item for item in self.cities if normalized(item) == place), "")
        # Short phone clips can drop the silent e. This applies to spoken
        # lookups only and still requires the canonical city on the live list.
        if not city and place == "travers city" and "traverse city" in self.cities:
            city = "traverse city"
        if city:
            return ServiceAreaResult("published", city.title(),
                                     f"Yes, {city.title()} is in our published service area. We can check the address and the work you need from there.")
        # "Do you service sump pumps?" and "Do you cover the cost?" aren't
        # locations. Only offer a manual check for a place-like response.
        if not match and (not re.fullmatch(r"[a-z]{3,}(?: [a-z]{3,})?", place) or re.search(
            r"\b(?:sorry|hello|hey|bye|goodbye|thanks|thank|more|nothing|okay|yeah|yes|nope|help|repeat|again|"
            r"question|where|what|how|why|when|call|need|leak|leaks|wet|damp|seepage|cracks?|urgent|emergency)\b", place
        )):
            return None
        if policy_question(place) or classify_service(place)["service_key"]:
            return None
        if re.search(r"\b(?:damage|homes?|businesses|commercial|properties|rentals?|water|basements?|pumps?|"
                     r"foundations?|estimates?|inspections?|area|appointments?|work|house|job|emergencies|repairs?|"
                     r"it|that|this|you|me|my|our|northern|western|michigan|any|after|today|tomorrow|now|weekends?|"
                     r"time|evenings?|financing|an|a|the|all|no|not)\b", place):
            return None
        if re.fullmatch(r"[a-z]+(?: [a-z]+){0,3}", place):
            if not match and not retry and not re.search(r" (?:michigan|mi)$", words):
                return ServiceAreaResult("repeat_town", "", "I didn't catch a town on our service list. Could you repeat the town and state?")
            return ServiceAreaResult("manual_confirmation", "",
                                     "I don't see that location on our service list. I can take the address so we can check whether we cover it.")
        return None

    def direct_answer(self, query: str) -> str:
        text = normalized(query)
        if re.fullmatch(r"what (?:services(?: do you (?:offer|provide))?|do you do|kind of work do you do)", wording(query)):
            return "We handle water-damage restoration, basement waterproofing, and foundation repair. We also help with crawl spaces, mold remediation, sump pumps, and drainage."
        if estimate_inquiry(query) or any(term in text for term in (
            "free inspection", "inspection free", "free consultation", "free estimate", "estimate free",
        )):
            return "Yes, we offer free inspections and consultations. Recommendations and pricing depend on what we find at your property."
        if re.search(r"\b(?:how much|prices?|costs?|pricing|estimate over the phone)\b", text):
            return "The price depends on what's causing the problem, how much is affected, and how easy it is to reach. We offer free inspections to figure that out."
        if any(term in text for term in ("warranty", "guarantee")):
            return "Coverage depends on the system and your written agreement. I can take a message about the terms you'd like reviewed."
        if any(term in text for term in ("insurance", "direct billing", "deductible")):
            return "Your insurer decides what your policy covers. For billing or paperwork, I can take a message about your particular job."
        if any(term in text for term in ("open 24", "after hours", "emergency", "24 7")):
            return "You can call us day or night for urgent water damage. I can't promise an arrival time."
        if area := self.coverage_lookup(query):
            return area.message
        for key, aliases in SUPPORTED_ALIASES.items():
            if any(phrase_match(text, phrase) for phrase in aliases):
                return f"We help with {SERVICE_NAMES[key]}. We offer a free inspection to look at what's happening and talk through your options."
        for aliases in UNSUPPORTED_ALIASES.values():
            if any(phrase_match(text, phrase) for phrase in aliases):
                return "That is not a service Floodman advertises, but I can still collect the details and send them to the team for review."
        return ""
