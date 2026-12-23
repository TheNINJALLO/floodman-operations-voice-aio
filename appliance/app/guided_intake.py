"""Spoken intake helpers. No consent, contact authorization or routing decisions."""
from __future__ import annotations

import re

from app.intake import normalize_phone, normalized


OFFER = "I can pass your details to the team so they can call you back. Would that work for you?"
PERSON = "I can't put you through directly right now. Can I take a message for a callback?"
SCHEDULE = "I can't check or change appointments here. May I take a message for the team to call you back?"
BOOKING = "I can't book a visit here. Would you like the team to call you to arrange one?"
ROOFING_NOTICE = "We don't do roofing."
ROOFING = ROOFING_NOTICE + " Would you like me to take a message for the team?"
FOLLOW_UP = "Waiting for a call back can be frustrating. May I take a message so the team knows you're still waiting?"
MESSAGE = "I can get a message to the team for a callback. Does that work for you?"
RECHECK = "Would you like me to take a message for a callback?"
TOPIC = "What would you like me to pass along?"
DECLINED = "Of course. Is there something else I can help with?"
ADDRESS = "May I have the service address, including the city and ZIP code?"
ZIP_ASK = "And what's the ZIP code there?"
NUMBER_ASK = "What's the street number there?"
CITY_ASK = "What town is that in?"
WRAP = ("Does that cover your question?", "Did that help?")
PROMPTS = (OFFER, PERSON, SCHEDULE, BOOKING, ROOFING, FOLLOW_UP, MESSAGE, RECHECK, TOPIC,
           DECLINED, ADDRESS, ZIP_ASK, NUMBER_ASK, CITY_ASK, *WRAP)
NUMBERS = dict(zip("zero one two three four five six seven eight nine".split(), "0123456789"))


def screening(text: str) -> bool:
    return normalized(text) in {"call from google", "call from google assistant", "google call"}


def person_request(text: str) -> bool:
    words = normalized(text)
    # A name stays in the caller's original message. Do not look up a person
    # or assume the intended recipient is present or available.
    return bool(re.search(
        r"\b(?:(?:talk|speak) (?:with|to)|put me through to|connect me (?:to|with)) "
        r"(?:(?:a|an|the|your|someone in the) )?(?!(?:you|me|a|the|someone about|someone regarding)\b)"
        r"(?:[a-z]+(?: [a-z]+)?)(?: please| right now)?$", words,
    ) or re.fullmatch(r"is (?:(?:the |a )?(?:office|technician|manager|owner|receptionist)|"
                      r"(?!there|anyone|that|it|water|service|someone|help|financing)[a-z]+) (?:there|available|in today)", words))


def existing_visit(text: str) -> bool:
    return bool(re.search(
        r"\b(?:reschedule|cancel|move|change|check|confirm|look up) (?:my |our |the |an |a )?(?:appointment|visit|inspection)\b|"
        r"\b(?:my appointment|my scheduled visit|when are you coming|you came out|you did work for me|"
        r"you worked on|you were here|my last appointment|my previous appointment)\b", normalized(text)))


def booking_request(text: str) -> bool:
    return bool(re.search(
        r"\b(?:schedule|book|set up|arrange) (?:me |us )?(?:for )?(?:a |an |my |the |another )?"
        r"(?:free )?(?:appointment|inspection|visit|estimate|consultation)\b", normalized(text)
    ))


def message_only(text: str) -> bool:
    return bool(re.fullmatch(
        r"(?:(?:i (?:want|need|would like|d like) to|can i|may i|could i|could you|can you|please) )?"
        r"(?:leave|take|give you) a message(?: for (?!the team about)[a-z]+(?: [a-z]+)?)?(?: please)?", normalized(text)
    ))


def callback_timing(text: str) -> bool:
    return bool(re.search(
        r"\b(?:when|how soon|how long|what time)\b.{0,60}\b(?:call(?: me| us)? back|callback|hear (?:back|from)|"
        r"get back to (?:me|us))\b", normalized(text)))


def still_waiting(text: str) -> bool:
    return bool(re.search(
        r"\b(?:no one|nobody|you never|they never) (?:has |ever )?(?:called|got back to) (?:me|us)|"
        r"\b(?:haven t heard (?:back|from)|still waiting for (?:a |my )?call)", normalized(text)))


def general_message(text: str) -> bool:
    return bool(re.search(r"\b(?:vendor|employment|hiring|job application|accounts payable|billing question|question about billing|"
                          r"question about (?:a|my|an) (?:bill|invoice)|personal message|sales call)\b", normalized(text)))


def message_pushback(text: str) -> bool:
    return bool(re.search(r"\b(?:why (?:can t|can not|won t|isn t|is|can|doesn t)|why not|nobody (?:answers|picks up)|"
                          r"can t (?:i|you) just (?:talk|speak|connect))\b", normalized(text)))


def offer_reply(text: str) -> str:
    """Interpret only the invitation to continue this conversation."""
    words = normalized(text)
    if re.fullmatch(r"(?:(?:oh|well|ok|okay) )?(?:yes|yeah|yep|sure|mhm|mm hmm|uh huh|please|"
                    r"ok|okay|o k|go ahead|i think so|absolutely|all right|alright|that works|sounds good|"
                    r"that s (?:fine|okay|great|right)|let s do that|please do|that would be (?:great|fine))"
                    r"(?: please| thanks| thank you| go ahead| that s fine| that works| sure)?", words):
        return "accept"
    if re.fullmatch(r"(?:no|nope|nah|no thanks|no thank you|not now|rather not|i don t think so|"
                    r"i d rather not|no callback|(?:please )?(?:don t|do not) call me|i don t want (?:you to call|a callback)|i ll call back)", words):
        return "decline"
    return ""


def spoken_callback(text: str) -> str:
    words = re.sub(r"^(?:(?:no|actually|it s|it is|use|my number is|call me at|the number is) )+", "", normalized(text))
    digits = "".join(NUMBERS.get(word, word) for word in words.split())
    return normalize_phone(digits) if re.fullmatch(r"1?\d{10}", digits) else ""


def missing_address_part(address: str, asked: list[str]) -> str:
    if not re.match(r"^\d+", address) and "number" not in asked:
        return "number"
    no_zip = re.sub(r"\b\d{5}(?:-\d{4})?\s*[.]?$", "", address).strip(" .,")
    if "city" not in asked and re.search(
        r"\b(?:street|st|road|rd|avenue|ave|lane|ln|court|ct|drive|dr|boulevard|blvd|crescent|cres|way|highway|hwy)"
        r"\.?(?:[ ,]+(?:mi|michigan))?$", no_zip, re.I
    ):
        return "city"
    if "zip" not in asked and not re.search(r"\S[ ,]+\d{5}(?:-\d{4})?\s*[.]?$", address):
        return "zip"
    return ""


def part_question(part: str) -> str:
    return {"zip": ZIP_ASK, "number": NUMBER_ASK, "city": CITY_ASK}[part]


def complete_address_part(address: str, part: str, text: str) -> str:
    """Accept explicit digits only. Preserve an existing street, unit and town."""
    value = re.sub(r"^(?:(?:it s|its|it is|the|my|that s|zip|zip code|street number|number|is) )+",
                   "", normalized(text))
    if part == "city":
        if not re.fullmatch(r"[a-z]+(?: [a-z]+){0,3}", value) or value in {"yes", "no", "okay", "unknown"}:
            return ""
        street, _, zip_code = address.rstrip(" .").rpartition(" ")
        if re.fullmatch(r"\d{5}(?:-\d{4})?", zip_code):
            return f"{street.rstrip(',')}, {value.title()} {zip_code}"
        return f"{address.rstrip(' .,')}, {value.title()}"
    digits = "".join(NUMBERS.get(token, token) for token in value.split())
    if part == "zip" and re.fullmatch(r"\d{5}", digits):
        return f"{address.rstrip(' .')} {digits}"
    if part == "number" and re.fullmatch(r"\d{1,6}", digits):
        return f"{digits} {address}"
    return ""
