"""Stage-aware local streaming ASR; no provider socket or business authority."""
from __future__ import annotations

import asyncio
import re
import time
from collections.abc import AsyncIterator, Callable

import numpy as np

from app.call_diagnostics import emit_current
from app.company_conversation import estimate_request_followup, estimate_wait
from app.guided_intake import screening
from app.config import Settings
from app.conversation import closing_finished, gratitude, hold_requested, unfinished_turn
from app.intake import normalized
from app.prepared_answers import wording
from app.local_trial_assets import verify_speech_assets
from app.audio import rms
from app.speech_activity import SpeechActivity
from app.silero_gate import SileroGate, load_silero_session
from app.stt import LocalSTT
from app.tel_agent_runtime import TelAgentTranscriptTurn


def _contact_stage(stage: str) -> bool:
    return stage.removeprefix("confirm_") in {"name", "last_name", "phone", "address", "email"}


def endpoint_ms(settings: Settings, stage: str, text: str = "") -> int:
    if stage == "email":
        result = settings.email_endpoint_silence_ms
    elif stage.startswith("confirm_"):
        result = settings.endpoint_silence_ms
    elif stage in {"name", "last_name", "phone", "address"}:
        result = settings.contact_endpoint_silence_ms
    else:
        result = max(settings.endpoint_silence_ms, settings.conversation_endpoint_silence_ms)
        if stage in {"issue", "service_detail", "anything_else", "additional_message"}:
            result = max(result, 800)
    if text and unfinished_turn(text):
        result = max(result, 1400)
    return result


def needs_conversation_recovery(stage: str, text: str) -> bool:
    """Spend CPU on unclear turns, retaining the immediate path for clear words."""
    words = normalized(text)
    if not words:
        return True
    if unfinished_turn(text) or closing_finished(text) or gratitude(text) or hold_requested(text):
        return False
    if words in {"yes", "yeah", "yep", "no", "nope", "okay", "ok"}:
        return False
    if stage == "water_condition":
        return True  # Accurate negation matters to the existing urgency rules.
    if stage == "issue" and screening(text):
        return False
    if re.search(r"\bmy (?:email|address|phone|number)\b|@", text, re.I):
        return True
    # The streaming recognizer can already hear complete short follow-ups.
    # This only skips a second transcription. The conversation planner still
    # requires a preceding offer and decides what the caller is referring to.
    if stage in {"issue", "anything_else", "additional_message"} and (
        estimate_request_followup(text) or estimate_wait(text, followup=True)
    ):
        return False
    question = wording(text)
    if question in {"what do you do", "do you fix foundation cracks", "do you encapsulate crawl spaces"}:
        return False
    if re.fullmatch(r"(?:do|can) you (?:do|install|repair|replace|work on) (?:asphalt |metal )?"
                    r"(?:roofs?|roofing|shingles)(?: too)?", question):
        return False
    if re.search(r"\b(?:northern michigan|west michigan|grand rapids|traverse? city|service area|what services|"
                 r"water ?proofing|encapsulation|remediation)\b", words):
        return False
    known = r"\b(?:mold|mould|water|damp|leak|leaking|flood|flooding|basement|crawl ?space|foundation|sump|drain|crack|bathroom|kitchen|bedroom|garage|wall|walls|floor|floors|ceiling|moisture|humidity|estimates?|inspections?|consultations?|cost|price|pricing|warranty|insurance|commercial|business|years|door|entrance|gate|dog|callback|lunch|morning|afternoon|evening|yesterday|today|week|weeks|month|months|rain|worried|scared|stressed)\b"
    return not bool(re.search(known, words))


class StreamingLocalSTT:
    streaming = True
    stage_aware = True
    activity_aware = True
    provider_name = "local-sherpa-zipformer-int8"

    def __init__(self, settings: Settings):
        self.settings = settings
        self.recognizer = None
        self.fallback = LocalSTT(settings)
        self._start_lock = asyncio.Lock()
        self._decode_lock = asyncio.Lock()
        self._conversation_recovery: asyncio.Task[str] | None = None
        self._contact_worker: asyncio.Task[str] | None = None

    def _prepare_contact(self, pcm: bytes) -> asyncio.Task[str] | None:
        """Start at most one optional local decode across all calls, never queue one."""
        if self._contact_worker is not None:
            return None
        task = asyncio.create_task(self.fallback.transcribe(pcm, 8000, contact=True))
        self._contact_worker = task

        def release(done: asyncio.Task[str]) -> None:
            # A discarded faster-whisper worker can still finish in its thread.
            # Observe its exception without retaining audio or text on the service.
            if not done.cancelled():
                done.exception()
            self._contact_worker = None

        task.add_done_callback(release)
        return task

    async def _recover_conversation(self, text: str, pcm: bytes, stage: str) -> str:
        """Use the existing local decoder without allowing slow work to queue."""
        if self._conversation_recovery is not None and not self._conversation_recovery.done():
            emit_current("stt_recovery_skipped", reason="decoder_busy", stage=stage)
            return text
        task = asyncio.create_task(self.fallback.transcribe(pcm, 8000, endpointed=True))
        self._conversation_recovery = task
        task.add_done_callback(lambda done: done.exception() if not done.cancelled() else None)
        started = time.perf_counter()
        try:
            async with asyncio.timeout(2.5):
                recovered = await asyncio.shield(task)
            emit_current("stt_recovered", reason="local_whisper_conversation", stage=stage,
                         duration_ms=(time.perf_counter() - started) * 1000)
            return recovered or text
        except TimeoutError:
            emit_current("stt_recovery_skipped", reason="decoder_deadline", stage=stage)
        except Exception as exc:
            emit_current("stt_recovery_skipped", reason="decoder_unavailable", stage=stage, error_type=type(exc).__name__)
        return text

    @property
    def ready(self) -> bool:
        return self.recognizer is not None and (not self.settings.sherpa_whisper_fallback or self.fallback._model is not None)

    async def start(self) -> None:
        async with self._start_lock:
            if self.ready:
                return
            await asyncio.to_thread(verify_speech_assets, self.settings.local_trial_dir)
            await asyncio.to_thread(load_silero_session, str((self.settings.local_trial_dir / "vad/silero.onnx").resolve()))

            def load():
                import sherpa_onnx
                root = self.settings.local_trial_dir / "asr"
                return sherpa_onnx.OnlineRecognizer.from_transducer(
                    tokens=str(root / "tokens.txt"), encoder=str(root / "encoder.onnx"),
                    decoder=str(root / "decoder.onnx"), joiner=str(root / "joiner.onnx"),
                    num_threads=self.settings.sherpa_threads, provider="cpu",
                    sample_rate=16000, enable_endpoint_detection=False,
                )

            self.recognizer = await asyncio.to_thread(load)
            if self.settings.sherpa_whisper_fallback:
                await self.fallback.start()

    async def transcribe_local(self, pcm: bytes, sample_rate=8000, *, contact=False) -> str:
        # Used only if the continuous recognizer fails. It retains the existing
        # local contact spelling path and cannot enable an external recognizer.
        return await self.fallback.transcribe(pcm, sample_rate, contact=contact)

    def _decode(self, stream, frame: bytes = b"", *, final=False) -> str:
        if frame:
            samples = np.frombuffer(frame, dtype="<i2").astype(np.float32) / 32768.0
            stream.accept_waveform(8000, samples)
        if final:
            stream.accept_waveform(8000, np.zeros(2400, dtype=np.float32))
            stream.input_finished()
        while self.recognizer.is_ready(stream):
            self.recognizer.decode_stream(stream)
        return self.recognizer.get_result(stream).strip()

    async def stream_turns(self, audio: AsyncIterator[bytes], *, get_stage: Callable[[], str] = lambda: "issue", activity: SpeechActivity | None = None) -> AsyncIterator[TelAgentTranscriptTurn]:
        await self.start()
        activity = activity if activity is not None else SpeechActivity()
        stream = self.recognizer.create_stream()
        gate = SileroGate(self.settings.local_trial_dir / "vad/silero.onnx")
        buffer = bytearray()
        voiced_ms = silence_ms = elapsed_ms = idle_ms = 0.0
        active = False
        stage = "issue"
        last_speech_at = None
        previous_text = ""
        early: asyncio.Task[str] | None = None
        attempted = False

        async def finish() -> TelAgentTranscriptTurn | None:
            async with self._decode_lock:
                text = await asyncio.to_thread(self._decode, stream, final=True)
            if voiced_ms < min(80, self.settings.minimum_speech_ms):
                return None
            contact = _contact_stage(stage)
            # Contact values retain the established higher-accuracy decoder.
            # Streaming partials are for turn timing, never verified facts.
            if self.settings.sherpa_whisper_fallback and contact:
                emit_current("stt_fallback", reason="local_whisper_contact")
                candidate = ""
                if early is not None and not early.cancelled():
                    try:
                        candidate = await asyncio.shield(early)
                    except Exception:
                        emit_current("stt_overlap", stage=stage, outcome="retry")
                if candidate.strip():
                    text = candidate
                    emit_current("stt_overlap", stage=stage, outcome="used")
                else:
                    text = await self.fallback.transcribe(bytes(buffer), 8000, contact=True)
            elif self.settings.sherpa_whisper_fallback and (not text or (stage in {
                "issue", "service_detail", "affected_area", "timing_summary", "source_summary",
                "water_condition", "anything_else", "additional_message",
            } and needs_conversation_recovery(stage, text))):
                text = await self._recover_conversation(text, bytes(buffer), stage)
            emit_current("stt_completed", chars=len(text), stage=stage, reason="stream_endpoint")
            return TelAgentTranscriptTurn(text=text, audio_ended_at=last_speech_at, heard_audio=True)

        async for frame in audio:
            if not frame:
                continue
            if activity.reset_requested:
                stream = self.recognizer.create_stream()
                buffer.clear()
                voiced_ms = silence_ms = elapsed_ms = idle_ms = 0
                active = False
                previous_text = ""
                early, attempted = None, False
                gate.reset()
                activity.reset_requested = False
            if len(frame) % 2:
                raise ValueError("Local recognizer requires complete PCM16 samples")
            duration = len(frame) / 16
            probability = gate.probability(frame)
            energy = rms(frame)
            voiced = probability is not None and probability >= self.settings.silero_threshold and energy >= max(80, min(1500, activity.background_energy * 1.5))
            # Even a short sound below the VAD threshold invalidates a readback.
            # Never let an earlier fragment survive a correction or spelling pause.
            if early is not None and energy >= 80:
                emit_current("stt_overlap", stage=stage, outcome="discarded")
                early = None
            async with self._decode_lock:
                text = await asyncio.to_thread(self._decode, stream, frame)
            if text and text != previous_text:
                emit_current("stt_partial", chars=len(text), stage=get_stage())
                previous_text = text
            if voiced:
                attempted = False
                activity.voiced()
                if not active:
                    stage = get_stage()
                    active = True
                    emit_current("speech_started", stage=stage)
                voiced_ms += duration
                silence_ms = 0
                last_speech_at = time.perf_counter()
            elif active:
                silence_ms += duration
            if active:
                elapsed_ms += duration
                buffer.extend(frame)
                endpoint = endpoint_ms(self.settings, stage, text)
                ended = silence_ms >= endpoint
                limited = elapsed_ms >= self.settings.maximum_utterance_seconds * 1000
                # Overlap high-accuracy recognition with quiet time. Keep listening
                # until the original endpoint, even when the result is ready.
                if (not attempted and not ended and not limited and self.settings.sherpa_whisper_fallback
                        and _contact_stage(stage) and voiced_ms >= min(80, self.settings.minimum_speech_ms)
                        and silence_ms >= (400 if stage == "email" else 180) and energy < 80):
                    attempted = True
                    early = self._prepare_contact(bytes(buffer))
                if ended or limited:
                    activity.decoding = True
                    try:
                        turn = await finish()
                    finally:
                        activity.decoding = False
                    if turn is not None:
                        yield turn
                    stream = self.recognizer.create_stream()
                    buffer.clear()
                    voiced_ms = silence_ms = elapsed_ms = idle_ms = 0
                    active = False
                    previous_text = ""
                    early, attempted = None, False
            else:
                # Preserve a short onset for the optional contact decoder.
                buffer.extend(frame)
                del buffer[:max(0, len(buffer) - int(16 * self.settings.input_preroll_ms))]
                idle_ms += duration
                if idle_ms >= self.settings.no_input_timeout_seconds * 1000:
                    stream = self.recognizer.create_stream()
                    idle_ms = 0
                    previous_text = ""
        if active:
            turn = await finish()
            if turn is not None:
                yield turn
