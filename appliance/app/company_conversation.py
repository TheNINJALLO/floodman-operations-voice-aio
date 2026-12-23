"""Per-call context for company questions, separate from business authority."""
from __future__ import annotations

import re
from app.intake import classify_service, normalized


def estimate_inquiry(text: str) -> bool:
    """Recognize an offer inquiry even without punctuation or a clean onset.

    Telephone ASR can lose the subject or hear "free" as "pre". The offer
    verb and service noun still identify the question; no caller data or
    price is inferred from the damaged words.
    """
    words = normalized(text)
    topic = r"(?:estimates?|inspections?|consultations?)"
    return bool(re.fullmatch(rf"(?:free |pre )?{topic}", words) or re.search(
        rf"\bhow much (?:do|would|will) you charge (?:to (?:do|perform)|for) (?:(?:a|an|the) )?{topic}\b", words) or re.search(
        rf"\b(?:do|offer|provide|give)(?: (?:you|you guys|you guise|floodman))?"
        rf"(?: (?:do|offer|provide|give))? (?:free |pre )?{topic}\b", words) or re.search(
        rf"\b(?:is|are) (?:(?:a|an|the|your|these|those) )?{topic} (?:really )?free\b|"
        rf"\b(?:do|would|will) you charge(?: (?:me|us|anything))? for (?:(?:a|an|the) )?{topic}\b|"
        rf"\bis there (?:a )?(?:charge|fee) for (?:(?:a|an|the) )?{topic}\b|"
        rf"\b(?:does|do|would|will) (?:(?:a|an|the|your) )?{topic} cost\b", words))


def question_words(text: str) -> bool:
    words = normalized(text)
    # People routinely introduce a question with a social phrase, rather than
    # starting with "what" or "do". Keep the original transcript unchanged.
    words = re.sub(r"^(?:(?:oh|well|um|uh|hey|hello|hi|okay|ok|so|and|also|but|please|thanks|thank you) )+", "", words)
    introduction = re.match(r"^i (?:(?:was|am|m) )?(?:just )?(?:wondering|curious|wondered|wanted to (?:ask|know)) (?:if |whether )?", words)
    if introduction:
        words = words[introduction.end():]
    return bool((introduction and words) or estimate_inquiry(text) or re.search(r"\b(?:what does .+ involve|how does .+ work)\b", words) or re.match(
        r"^(?:what|when|where|who|why|which|how|do you|does|(?:can|could|would|will|should|are) (?:you|i|we|it|that|this|they|there)|is (?:it|that|this|there|a|an|the|your|my|floodman)|tell me|explain|i was wondering|i m wondering|i am wondering|i m curious|i am curious)\b", words))


def is_question(text: str, *, has_topic: bool = False) -> bool:
    words = normalized(text)
    return bool("?" in text or question_words(text) or (has_topic and re.match(r"^(?:and |but )?(?:what about|how about|does that|would that|can that|is that|will that)\b", words)))


def search_query(text: str, dialogue: dict, description: str = "") -> str:
    topic = classify_service(text).get("service_key", "")
    if topic or re.search(r"\b(?:basements?|foundations?|crawlspaces?|sump pumps?)\b", normalized(text)):
        return text
    if re.search(r"\b(?:it|that|this|those|they|process|also|too)\b", normalized(text)):
        previous = dialogue.get("turns", [])[-1:]
        return " ".join([text, dialogue.get("topic", ""), *(turn["question"] for turn in previous), description[:400]])
    return text


def needs_detail(text: str) -> bool:
    return bool(re.search(
        r"\b(?:how|why|explain|tell me|what|compare|difference|"
        r"versus|involve|process|include|which|cause|always|never|prevent|safe|health|cure|toxic)\b", normalized(text)))


def policy_question(text: str) -> bool:
    return bool(re.search(r"\b(?:cost|price|pricing|free|charge|charges|estimate|warranty|guarantee|insurance|deductible|billing|coverage|hours|open|emergency|serve|service area|come to)\b", normalized(text)))


def missing_answer(text: str) -> str:
    """Ask for a clearer service name without guessing what the caller said."""
    words = normalized(text)
    if not policy_question(text) and re.match(r"^(?:do|can|could) you (?:guys |guise )?(?:do|handle|work on|help with|take care of)\b", words):
        return "Sorry, I missed the kind of work you meant. What's going on at the property?"
    if re.search(r"\b(?:office hours|open|close|closed)\b", words):
        return "I don't have the regular office hours here. You can call any time for urgent water damage."
    return "I don't have that detail handy. I can take a message if you'd like."


def incoming_water(text: str) -> bool:
    return bool(re.search(r"\bwater (?:(?:that s|that is|s|is) )?(?:coming|getting|leaking|seeping) (?:in|into)\b", normalized(text)))


def process_question(text: str) -> bool:
    words = normalized(text)
    return bool(not policy_question(text) and re.search(
        r"\b(?:process|involves?|what happens|what do you do|how (?:do|can|does|would|is)|what (?:do|does|would|might|can|tools|equipment)|"
        r"inspect|walk me through|how it works|explain|tell me about)\b", words
    ) and not re.search(r"\b(?:how long|how much|safe|unsafe|danger|health|cure|guaranteed|always|never|prevent|"
                         r"medical|asthma|price|duration|financing|appointment|specific|toxic|test|testing|"
                         r"brands?|coverage|diagnose|how soon|how often|how many|time|will it|not|don t|"
                         r"myself|diy|do i|can i|should i|i use|fee|payment|trucks?|colors?)\b", words))


def supportive_opening(text: str) -> str:
    words = normalized(text)
    if re.search(r"\b(?:not worried|not scared|not stressed|don t worry)\b", words):
        return ""
    if re.search(r"\b(?:i m|i am|we re|we are|i feel) (?:really |very |so |a little )?(?:worried|scared|stressed|overwhelmed|frustrated|upset)\b", words) or "i don t know what to do" in words:
        return "Let's take this one step at a time. "
    return ""


def context_summary(dialogue: dict, description: str) -> str:
    # Last question plus topic resolves references without resending an entire
    # generated answer on the CPU prompt path. Full history remains in memory.
    turns = dialogue.get("turns", [])[-1:]
    concern = f"Concern: {description[:120]}. " if description else ""
    return (concern + f"Topic: {dialogue.get('topic', '')}. " + " ".join(
        f"Previous question: {turn['question'][:150]}" for turn in turns
    ))[:400]


def remember(dialogue: dict, question: str, answer: str, topic: str = "") -> None:
    if topic:
        dialogue["topic"] = topic
    dialogue["turns"] = [*dialogue.get("turns", []), {"question": question[:400], "answer": answer[:900]}][-4:]


def safe_answer(text: str) -> bool:
    words = normalized(text)
    return bool(text.strip() and len(text) < 1000 and not re.search(
        r"\b(?:i ve|i have|we ve|we have|i just|we just) (?:booked|scheduled|transferred|charged|verified|cancelled)|"
        r"\b(?:i can|we can|i will|we will|i ll|we ll|let me) (?:book|schedule|transfer|verify|charge|cancel)\b|"
        r"\b(?:your appointment is|you are verified|your account is verified|guaranteed arrival|will arrive in|will be there in)\b", words
    ) and not re.search(r"\$\s*\w|\bdollars\b", text, re.I))
