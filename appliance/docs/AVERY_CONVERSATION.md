# Avery's conversation flow

The owner's supplied OutreachGenius campaign prompt informs the immediate
wording in `app/call_style.py` and the optional wording model in
`app/tel_agent_runtime.py`. Routine replies remain immediate: no model rewrite
is required before each question. The caller speaks to Avery, Floodman's
digital assistant; direct identity questions receive a truthful automated-system
description. The assistant and simulator pages use the same name.

Applied conversation goals:

- Calm, friendly, concise wording, one question per turn, and a brief handoff.
- Ask for first and last name. If only one name is given, ask for the missing
  last name once. Refusal or a mononym is accepted without inventing a surname.
- A negative confirmation means the candidate is wrong. It does not decline
  collection. Clear the rejected address and its service-area result, collect
  the correction, then wait for confirmation. Explicit refusals still work;
  two rejected addresses are marked unavailable for staff follow-up.
- Accept an explicitly introduced corrected address later in the call,
  including a street number spoken as individual digits, and reconfirm it.
- Spell the email local part at normal speed, with the domain spoken naturally.
  The stored address remains exact and unconfirmed until the caller agrees.
- Ask the anything-else question once, acknowledge extra details without
  repeating it, answer questions, and let the caller finish. Holds, unfinished
  thoughts, and farewell corrections remain possible.
- Close warmly with the callback timeframe, thanks, and a brief personal
  farewell. Do not recite the message back at the end.

Existing deterministic emergency routing, business facts, account verification,
and compliance controls retain their authority. Conflicting historical campaign
instructions do not change those decisions.

## Follow-up questions and pauses

An estimate question can arrive during a readback or after the last intake
question. Avery distinguishes the offer, the wait for a visit and a request
for an estimate. The configured callback window applies to a return call.
It never supplies an arrival time or a booking. An explicit request such as
“could I get one?” can refer to the preceding estimate discussion. A bare
“yes” cannot start that request. Contact confirmations remain separate.

An explicit goodbye during intake uses the ordinary caller hangup path,
preserving the partial record without marking it complete. A caller who
interrupts that farewell can still correct the pending detail.

The knowledge model can use a short excerpt of the previous approved answer
to resolve references such as “those”. Its facts still come from the current
retrieval. A generated answer is never used as evidence for another one.

The streaming recognizer can start the same high-accuracy local contact
decoder during quiet audio. It keeps the original end-of-speech thresholds
and withholds the result until the pause is complete. Further speech, a
nonquiet frame or a stream reset discards the candidate. A failed or empty
candidate falls back to full audio. Only one optional decode may run at a
time across all calls. The diagnostic event `stt_overlap` records the stage
and outcome without duplicating personal details.

## Guided intake

The Grok account image sets `FLOODMAN_GUIDED_INTAKE=true`. Other images can
enable it with the same setting. Setting it to false restores the previous
intake sequence. The server and simulator use the same conversation code.

Avery explains the callback and waits for a response before requesting
details. A caller who asks for a person can first agree to leave a message,
then explain the subject. Non-property messages skip address and email.
An affirmative response to a callback offer cannot confirm a phone number,
verify an account, authorize outreach or book an appointment.

The assistant reads callback numbers in groups of three, three, two and
two digits. It asks separately about missing address details and accepts a
partial address for follow-up. Only a short Google screening announcement
on the first turn triggers a silent handoff. Speech cannot send keypad
tones. Active flood transfers continue to take priority over all collection.
Roofing remains outside the service list.
