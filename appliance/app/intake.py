from __future__ import annotations

import re
from typing import Any

PHONE_RE = re.compile(r"\+[1-9][0-9]{7,14}$")
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
SPELLED_SEPARATOR_RUN_RE = re.compile(r"(?<![a-z0-9])(?:[a-z0-9]\s*(?:-|,)\s*)+[a-z0-9](?![a-z0-9])")
SPELLED_PERIOD_RUN_RE = re.compile(r"(?<![a-z0-9])(?:[a-z0-9]\s*\.\s*){2,}(?![a-z0-9])")

SUPPORTED_ALIASES: dict[str, tuple[str, ...]] = {
    "water_damage_restoration": (
        "water damage", "water mitigation", "flood cleanup", "flooding", "flooded basement",
        "water extraction", "burst pipe", "water heater leak", "active leak",
        "standing water", "wet basement",
    ),
    "mold_remediation": ("mold", "mould", "mold remediation", "musty odor", "microbial growth"),
    "foundation_repair": ("foundation", "bowing wall", "bulging wall", "settlement", "structural crack", "carbon fiber"),
    "basement_waterproofing": ("waterproofing", "basement seepage", "wall seepage", "floor seepage", "drain tile", "moisture management"),
    "crawl_space_encapsulation": ("crawl space", "crawlspace", "encapsulation", "vapor barrier", "crawl space moisture"),
    "sump_pump_and_drainage": ("sump pump", "sump-pump", "drainage", "discharge line", "pit overflowing", "pump alarm"),
}

UNSUPPORTED_ALIASES: dict[str, tuple[str, ...]] = {
    "roofing": ("roof", "roofs", "roof repair", "roofing", "replace roof", "shingle", "shingles"),
    "plumbing": ("plumber", "plumbing repair", "fix faucet", "replace pipe", "sewer line repair"),
    "electrical": ("electrician", "electrical repair", "rewire", "breaker repair"),
    "hvac": ("hvac", "furnace repair", "air conditioner", "ac repair", "duct cleaning"),
    "septic": ("septic pumping", "septic repair", "septic tank"),
    "pest_control": ("pest control", "termite", "exterminator", "rodent removal"),
    "general_remodeling": ("kitchen remodel", "bathroom remodel", "handyman", "painting only", "drywall only"),
    "landscaping": ("landscaping", "tree removal", "lawn care", "snow removal"),
    "specialty_hazard": ("asbestos", "lead paint", "biohazard"),
}

AFFIRMATIVE = {"yes", "yeah", "yep", "correct", "right", "that's right", "that is right", "sounds right", "uh huh", "sure"}
NEGATIVE = {"no", "nope", "wrong", "incorrect", "not right", "that's wrong", "change it", "correction"}


def clean(value: Any, maximum: int = 12000) -> str:
    return re.sub(r"\s+", " ", str(value or "")).strip()[:maximum]


def normalized(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", " ", clean(value).lower()).strip()


def phrase_match(text: str, phrase: str) -> bool:
    candidate = normalized(phrase)
    return bool(candidate and re.search(rf"(?:^| ){re.escape(candidate)}(?:$| )", text))


def classify_service(description: Any) -> dict[str, str]:
    text = normalized(description)
    supported: list[tuple[int, str]] = []
    unsupported: list[tuple[int, str]] = []
    for key, phrases in SUPPORTED_ALIASES.items():
        score = sum(max(1, len(normalized(p).split())) for p in phrases if phrase_match(text, p))
        if score:
            supported.append((score, key))
    for key, phrases in UNSUPPORTED_ALIASES.items():
        score = sum(max(1, len(normalized(p).split())) for p in phrases if phrase_match(text, p))
        if score:
            unsupported.append((score, key))
    if supported and (not unsupported or max(supported)[0] >= max(unsupported)[0]):
        return {"service_status": "supported", "service_key": max(supported)[1]}
    if unsupported:
        return {"service_status": "unsupported", "service_key": max(unsupported)[1]}
    return {"service_status": "review", "service_key": ""}


def normalize_confirmation(value: Any) -> str:
    text = normalized(value)
    if text in {normalized(item) for item in NEGATIVE} | {"nah", "not correct", "not quite", "i don t think so"} or text.startswith(("no ", "nope ", "wrong ")) or re.search(r"\b(?:that s|that is|it s|it is) (?:wrong|incorrect|not (?:right|correct))\b", text):
        return "no"
    if text.startswith(("yes but ", "yeah but ")):
        return ""
    if text in {normalized(item) for item in AFFIRMATIVE} | {"mhm", "mm hmm", "i think so"} or text.startswith(("yes ", "correct ")):
        return "yes"
    return ""


def address_answer(value: str) -> str:
    """Remove an introduction and convert only an explicitly spoken digit run."""
    text = re.sub(
        r"^(?:(?:no|nope|actually|sorry)[,\s]+)*(?:(?:it is|it's|(?:the |my )?(?:correct |building |service )?address is)\s+)?",
        "", clean(value, 500), flags=re.I,
    )
    words = {"zero": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9"}
    match = re.match(r"(?:(?:zero|one|two|three|four|five|six|seven|eight|nine)[ ,]+)+", text, re.I)
    if match:
        text = "".join(words[word.lower()] for word in re.findall(r"[a-z]+", match[0], re.I)) + " " + text[match.end():]
    # Telephone ASR also renders a spelled house number as "1, 2, 3, Main"
    # or "1-2-3 Main". Leave ranges, unit numbers and numbered streets intact.
    digits = re.match(r"^(\d(?:\s*[,-]\s*\d){2,6}),?\s+(?=[A-Za-z])", text)
    if digits:
        text = re.sub(r"\D", "", digits[1]) + " " + text[digits.end():]
    return text


def classify_property_context(value: Any) -> str:
    text = normalized(value)
    residential = ("home", "house", "residential", "my residence", "homeowner")
    managed = ("business", "commercial", "office", "store", "rental property", "property manager")
    # Keep this correction scoped to the home/business question. Whisper can
    # render a short telephone answer of "home" as "hope".
    if text == "hope":
        return "Residential property"
    if any(term in text for term in residential):
        return "Residential property"
    if any(term in text for term in managed):
        return "Commercial or managed property"
    return ""


def normalize_phone(value: Any, *, default_country: str = "1") -> str:
    digits = re.sub(r"\D", "", str(value or ""))
    if len(digits) == 10:
        digits = default_country + digits
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if 8 <= len(digits) <= 15:
        return "+" + digits
    return ""


def normalize_email(value: Any) -> str:
    text = clean(value, 320).lower()
    text = re.sub(r",\s*(?=(?:at|dot)\b)", " ", text)
    # A caller may give the correction in the same turn as "no" or introduce
    # the address conversationally. Remove only a leading introduction; the
    # address itself remains deterministic and still has to pass EMAIL_RE.
    text = re.sub(
        r"^(?:(?:no|actually|sorry|correction)[,\s]+)*"
        r"(?:(?:my\s+)?email(?:\s+address)?\s+(?:is\s+)?|(?:it\s+is|it's)\s+)",
        "",
        text,
    )
    # Whisper can render a slowly spelled sequence such as "j o s h" as
    # "j-o-s-h" even when the caller never said "dash". It may also insert a
    # comma between two spelled runs, as in "j-o-s-h, s-h". Collapse only runs
    # of individual characters before translating an explicitly spoken "dash"
    # so legitimate names such as "mary-jane" remain intact.
    text = SPELLED_SEPARATOR_RUN_RE.sub(lambda match: re.sub(r"[\s,-]+", "", match.group(0)), text)
    # Whisper also writes slowly spoken initials as punctuation, for example
    # "J.O.". An intentionally spoken email period normally arrives as "dot",
    # so collapse only runs made entirely from single characters and periods.
    text = SPELLED_PERIOD_RUN_RE.sub(lambda match: re.sub(r"[\s.]+", "", match.group(0)), text)
    replacements = {
        " at ": "@", " dot ": ".", " underscore ": "_", " dash ": "-", " hyphen ": "-",
        " period ": ".", " gmail com": "gmail.com", " yahoo com": "yahoo.com",
        " outlook com": "outlook.com", " hotmail com": "hotmail.com",
    }
    padded = f" {text} "
    for old, new in replacements.items():
        padded = padded.replace(old, new)
    email = re.sub(r"\s+", "", padded.strip()).rstrip(".,;:!?")
    return email if EMAIL_RE.fullmatch(email) else ""


def normalize_name(value: Any) -> str:
    text = clean(value, 200).strip(" .,;:!?\t\r\n")
    text = re.sub(r"^(?:(?:uh+|um+|erm|well|yeah|yes)[,\s]+)+", "", text, flags=re.IGNORECASE)
    text = re.sub(
        r"^(?:my name is|this is|it is|it's|you can put (?:it )?under|put (?:it )?under)\s+",
        "",
        text,
        flags=re.IGNORECASE,
    )
    return clean(text, 120).strip(" .,;:!?\t\r\n")


def spoken_phone(value: str, *, grouped: bool = False) -> str:
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if grouped and len(digits) == 10:
        return ", ".join(" ".join(_spoken_character(digit) for digit in group)
                         for group in (digits[:3], digits[3:6], digits[6:8], digits[8:]))
    return ", ".join(_spoken_character(character) for character in digits)


def spoken_email(value: str, *, spell: bool = False) -> str:
    """Read words naturally; reserve local-part spelling for an explicit request."""
    names = {
        "@": "at",
        ".": "dot",
        "_": "underscore",
        "-": "hyphen",
        "+": "plus",
    }
    local, separator, domain = value.lower().partition("@")

    def read(part: str, *, spelling: bool = False) -> str:
        tokens = list(part) if spelling else re.findall(r"[a-z]+|[^a-z]", part)
        return (", " if spelling else " ").join(
            names.get(token, _spoken_character(token.upper() if spelling and token.isalpha() else token)) for token in tokens
        )

    return read(local, spelling=spell) + ((", at " if spell else " at ") + read(domain) if separator else "")


def spoken_address(value: str) -> str:
    """Read every address and ZIP digit separately while preserving the words."""
    suffixes = {"st": "Street", "ave": "Avenue", "rd": "Road", "blvd": "Boulevard",
                "dr": "Drive", "ln": "Lane", "ct": "Court", "cres": "Crescent"}
    # Only a street suffix, never the prefix in "St. Ignace" or "Dr. Smith".
    value = re.sub(r"(?<=[A-Za-z] )(st|ave|rd|blvd|dr|ln|ct|cres)\b\.?(?=[ ,]|$)",
                   lambda m: suffixes[m[1].lower()], clean(value, 500), count=1, flags=re.I)
    parts: list[str] = []
    for character in clean(value, 500).strip(" .,;:!?"):
        if character.isdigit():
            parts.append(f" {_spoken_character(character)}, ")
        else:
            parts.append(character)
    return re.sub(r"\s+", " ", "".join(parts)).strip(" ,")


def _spoken_character(value: str) -> str:
    return {
        "0": "zero",
        "1": "one",
        "2": "two",
        "3": "three",
        "4": "four",
        "5": "five",
        "6": "six",
        "7": "seven",
        "8": "eight",
        "9": "nine",
    }.get(value, value)


def detect_emergency(value: Any) -> bool:
    text = normalized(value)
    general_question = text.startswith((
        "do you ", "does floodman ", "can floodman ", "what services ",
        "do you handle ", "do you respond to ", "are you open for ",
    ))
    reported_condition = any(term in text for term in (
        " my ", " our ", " here ", "right now", "currently", "there is ",
        "there are ", "we have ", "i have ", "i need help", "still flowing",
    ))
    if general_question and not reported_condition:
        return False
    explicit = (
        "this is an emergency", "it is an emergency", "emergency right now",
        "need emergency help", "need emergency service now",
    )
    if any(term in text for term in explicit):
        return True

    sanitized = text
    for phrase in (
        "no safety concerns", "no electrical hazard", "no electrical", "not near electrical",
        "no sewage", "no gas odor", "no gas smell", "no sparks", "not sparking",
        "not unsafe", "no structural danger", "not an emergency",
        "no standing water", "without standing water", "not standing water",
        "not seeing standing water", "don t have standing water", "do not have standing water",
        "isn t any standing water", "isn t standing water", "no visible standing water",
    ):
        sanitized = sanitized.replace(phrase, " ")
    immediate_hazards = (
        "electrical panel", "water near electrical", "water by electrical", "live wire",
        "sparking", "sparks", "gas odor", "gas smell", "sewage backup", "sewage overflow",
        "collapse", "collapsing", "ceiling falling", "unsafe to enter", "structural danger",
    )
    if any(term in sanitized for term in immediate_hazards):
        return True

    inactive_water = any(
        term in text
        for term in (
            "water is off", "water shut off", "shut the water off", "water has stopped",
            "water stopped", "leak has stopped", "leak stopped", "not actively leaking",
            "not rising", "already contained", "is contained",
        )
    )
    active_water = (
        "water is rising", "water rising", "actively rising", "water is coming in",
        "water coming from", "still flowing", "still leaking", "actively leaking",
        "flooding now", "flooding right now", "water spreading", "burst pipe",
        "pipe burst", "pipe broke", "broken pipe", "overflowing", "cannot stop the water",
        "cant stop the water", "standing water",
    )
    return not inactive_water and any(term in sanitized for term in active_water)


def detect_flood_emergency(value: Any, *, context: str = "") -> bool:
    """Authorize a live handoff only for a reported, active flooding event.

    General hazards retain their separate safety alert. A damp room, historical
    damage, or a request for a human alone cannot authorize a live transfer.
    The newest report takes precedence over earlier active-water descriptions.
    """
    text = normalized(value)
    if re.search(r"\b(?:if|what if|suppose|hypothetically|in case)\b", text):
        return False
    if re.match(r"^(?:do you|does floodman|can floodman|what services|would you)\b", text) and not re.search(
        r"\b(?:my|our|here|right now|currently)\b", text
    ):
        return False
    if re.match(r"^(?:is|was|did|are|were|could|should|what|why|how)\b", text) and not re.search(r"\b(?:my|our)\b", text):
        # A lead-time question can be followed by a separate present-tense
        # report. Require the actual report, not a question about flood work.
        report = re.search(
            r"\b(?:estimate|inspection|consultation)(?:\s*\?\s+|\s+(?=the ))"
            r"(?:the )?(?:(?:basement )?water is (?:rising|pouring in|coming in|spreading)|"
            r"(?:basement|house|building) is flooding)(?: fast| right now| here)?[.!]*$",
            clean(value, 4000), re.I,
        )
        if not report:
            return False
    if re.search(r"\b(?:no water|water (?:is not|isn t|isn t still)|not (?:still|currently|actively))\b", text):
        return False
    inactive = r"\b(?:not (?:an emergency|flooding|rising|actively leaking)|no (?:flooding|active leak)|water (?:is off|shut off|has stopped|stopped)|(?:leak|flooding) (?:has stopped|stopped)|shut (?:the )?water off|already contained|is contained|has been contained|stopped coming in|no longer (?:rising|flooding|coming in)|it (?:has stopped|stopped)|only (?:damp|dampness))\b"
    if re.search(inactive, text):
        return False
    if re.search(r"\b(?:last (?:week|month|year|spring|summer|fall|winter)|(?:years?|months?|days?) ago|used to|previously|yesterday)\b", text) and not re.search(
        r"\b(?:right now|currently|still|today)\b", text
    ):
        return False
    water_context = bool(re.search(r"\b(?:water|flood\w*|pipe|leak\w*)\b", normalized(context) + " " + text))
    if not water_context:
        return False
    return bool(re.search(
        r"\b(?:water (?:is )?(?:rising|pouring in|gushing|spreading|coming in)|(?:still|actively) (?:flooding|flowing|leaking|coming in|rising)|(?:can t|cannot|unable to) stop (?:the )?water|(?:basement|house|home|building|room|crawlspace|crawl space) (?:is |s )?(?:flooding|flooded)|flooding (?:now|right now)|(?:flood|flooding|water) emergency)\b",
        text,
    ))


def human_requested(value: Any) -> bool:
    text = normalized(value)
    return any(term in text for term in (
        "human", "representative", "real person", "someone on the team", "operator", "transfer me",
        "speak to a person", "speak with a person", "talk to a person", "talk with a person",
    ))
