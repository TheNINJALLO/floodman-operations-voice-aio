from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import struct
import time
import uuid
from collections.abc import AsyncIterator

from app.audio import chunk_pcm, rms
from app.config import Settings
from app.call_diagnostics import CallDiagnostics, CallTrace, current_trace
from app.intake_flow import contact_endpoint_stage
from app.models import VoiceReply
from app.registry import CallRegistry
from app.speech_activity import SpeechActivity
from app.stt import LocalSTT
from app.tts import LocalTTS
from app.voice_core import VoiceCore, call_completed

logger = logging.getLogger(__name__)

TYPE_HANGUP = 0x00
TYPE_UUID = 0x01
TYPE_AUDIO = 0x10
TYPE_ERROR = 0xFF


class AudioSocketConnection:
    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, settings: Settings):
        self.reader = reader
        self.writer = writer
        self.settings = settings
        self.queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=1000)
        self.output_active = False
        self.closed = False
        self.reader_task: asyncio.Task | None = None
        self.close_reason = "open"
        self.barge_in_event = asyncio.Event()
        self._barge_audio = bytearray()
        self._barge_voiced_ms = 0.0
        self._barge_silence_ms = 0.0
        self.last_playback_fraction = 0.0
        self.last_stream_audio_bytes = 0
        self.trace: CallTrace | None = None
        self._response_since = time.perf_counter()
        self._first_audio_emitted = False
        self.dropped_frames = 0
        self._shutdown_started = False
        self.speech_activity = SpeechActivity()
        self._soft_speech = False
        self._echo_reported = False
        self._echo_filter = None
        if getattr(settings, "barge_in_echo_suppression", False):
            from app.playback_echo import PlaybackEchoFilter
            self._echo_filter = PlaybackEchoFilter()
        self._barge_gate = None
        self._capture_gate = None
        if getattr(settings, "local_voice_stack", "standard") == "streaming_trial":
            from app.silero_gate import SileroGate
            try:
                self._barge_gate = SileroGate(settings.local_trial_dir / "vad/silero.onnx")
                self._capture_gate = SileroGate(settings.local_trial_dir / "vad/silero.onnx")
            except Exception as exc:
                self._barge_gate = self._capture_gate = None
                logger.warning("Local speech gate unavailable; preserving energy-based interruption: %s", type(exc).__name__)

    def _voiced(self, payload: bytes, *, barge: bool = False) -> bool:
        gate = self._barge_gate if barge else self._capture_gate
        if gate is not None:
            try:
                probability = gate.probability(payload)
                if barge:
                    energy = rms(payload)
                    confidence = getattr(self.settings, "barge_in_vad_threshold", .75)
                    if probability is not None and probability < confidence:
                        self.speech_activity.background_energy = .97 * self.speech_activity.background_energy + .03 * energy
                    floor = max(self.settings.barge_in_energy_threshold, min(2000, self.speech_activity.background_energy * 1.8))
                    self._soft_speech = bool(probability is not None and probability >= confidence and energy >= max(80, self.speech_activity.background_energy * 1.2)) or self._soft_speech
                    return probability is not None and probability >= confidence and energy >= floor
                return probability is not None and probability >= self.settings.silero_threshold
            except Exception as exc:
                # A speech detector failure must not disable interruption or
                # disconnect the caller. Fall back to the existing local gate.
                self.event("vad_fallback", level="warning", reason="energy_gate", error_type=type(exc).__name__)
                if barge:
                    self._barge_gate = None
                else:
                    self._capture_gate = None
        threshold = self.settings.barge_in_energy_threshold if barge else self.settings.vad_energy_threshold
        return rms(payload) >= threshold

    def event(self, event: str, **details) -> None:
        if self.trace is not None:
            try:
                self.trace.emit(event, **details)
            except Exception:
                logger.warning("Unable to queue call diagnostic event")

    def _first_audio(self) -> None:
        if not self._first_audio_emitted:
            self._first_audio_emitted = True
            delay = (time.perf_counter() - self._response_since) * 1000
            self.event("first_audio", first_audio_ms=max(0, delay),
                       level="warning" if delay >= getattr(self.settings, "call_slow_response_ms", 2000) else "info")

    async def read_frame(self) -> tuple[int, bytes]:
        header = await self.reader.readexactly(3)
        kind, size = header[0], struct.unpack("!H", header[1:])[0]
        return kind, await self.reader.readexactly(size) if size else b""

    async def start(self) -> str:
        kind, payload = await asyncio.wait_for(self.read_frame(), timeout=5.0)
        if kind != TYPE_UUID or len(payload) != 16:
            raise ValueError("AudioSocket did not begin with a 16-byte UUID frame")
        call_uuid = str(uuid.UUID(bytes=payload))
        self.reader_task = asyncio.create_task(self._reader_loop())
        return call_uuid

    async def _reader_loop(self) -> None:
        try:
            while True:
                kind, payload = await self.read_frame()
                if kind == TYPE_HANGUP:
                    self.close_reason = "asterisk_hangup_frame"
                    break
                if kind == TYPE_AUDIO and payload:
                    if self._echo_filter is not None:
                        payload = self._echo_filter.filter(payload)
                        if self._echo_filter.last_correlation and not self._echo_reported:
                            self.event("playback_echo_suppressed", confidence=self._echo_filter.last_correlation)
                            self._echo_reported = True
                    if self.output_active and self.settings.barge_in_enabled:
                        self._capture_barge_in(payload)
                    elif not self.output_active:
                        self._queue_audio(payload)
                elif kind == TYPE_ERROR:
                    self.close_reason = "asterisk_error_frame"
                    self.event("audio_error", level="error", reason=self.close_reason)
                    logger.warning("call_event stage=audiosocket_error code=%s", payload.hex())
                    break
        except asyncio.IncompleteReadError:
            self.close_reason = "socket_eof"
        except ConnectionResetError:
            self.close_reason = "socket_reset"
        except BrokenPipeError:
            self.close_reason = "broken_pipe"
        finally:
            self.closed = True
            with contextlib.suppress(asyncio.QueueFull):
                self.queue.put_nowait(None)

    def _queue_audio(self, payload: bytes) -> None:
        try:
            self.queue.put_nowait(payload)
        except asyncio.QueueFull:
            self.dropped_frames += 1
            if self.dropped_frames == 1:
                self.event("input_audio_dropped", level="warning", queue_depth=self.queue.qsize())

    @staticmethod
    def _duration_ms(payload: bytes) -> float:
        return (len(payload) / 2 / 8000) * 1000

    def _reset_barge_in(self) -> None:
        self._barge_audio.clear()
        self._barge_voiced_ms = 0.0
        self._barge_silence_ms = 0.0
        self._soft_speech = False
        if self._barge_gate is not None:
            self._barge_gate.reset()

    def _capture_barge_in(self, payload: bytes) -> None:
        if self.barge_in_event.is_set():
            self._queue_audio(payload)
            return

        duration_ms = self._duration_ms(payload)
        self._barge_audio.extend(payload)
        retained_ms = self.settings.barge_in_preroll_ms + self.settings.barge_in_min_speech_ms
        maximum_bytes = max(2, int(8000 * 2 * retained_ms / 1000))
        if len(self._barge_audio) > maximum_bytes:
            del self._barge_audio[: len(self._barge_audio) - maximum_bytes]

        energy = rms(payload)
        if self._voiced(payload, barge=True):
            self.speech_activity.voiced()
            self._barge_voiced_ms += duration_ms
            self._barge_silence_ms = 0.0
        elif self._barge_voiced_ms:
            self._barge_silence_ms += duration_ms
            if self._barge_silence_ms > getattr(self.settings, "barge_in_max_gap_ms", 120):
                self._barge_voiced_ms = 0.0
                self._barge_silence_ms = 0.0

        if self._barge_voiced_ms >= self.settings.barge_in_min_speech_ms:
            buffered = bytes(self._barge_audio)
            self._reset_barge_in()
            self.barge_in_event.set()
            self._queue_audio(buffered)
            self.event("barge_in", energy=energy, buffered_audio_bytes=len(buffered))
            logger.info(
                "call_event stage=barge_in_detected energy=%d buffered_audio_bytes=%d",
                energy,
                len(buffered),
            )

    def _queued_speech_waiting(self) -> bool:
        """Preserve speech received while the previous turn was being processed."""
        frames: list[bytes] = []
        while True:
            try:
                frame = self.queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            if frame is None:
                continue
            frames.append(frame)

        for frame in frames:
            self._capture_barge_in(frame)

        if self.barge_in_event.is_set():
            logger.info("call_event stage=queued_barge_in_detected buffered_frames=%d", len(frames))
            return True
        return False

    async def clear_audio(self) -> None:
        while True:
            try:
                self.queue.get_nowait()
            except asyncio.QueueEmpty:
                return

    async def inbound_frames(self) -> AsyncIterator[bytes]:
        """Yield caller media continuously to Tel-Agent's streaming STT socket."""

        while not self.closed:
            frame = await self.queue.get()
            if frame is None:
                return
            if frame:
                yield frame

    def begin_provider_output(self, *, since: float | None = None) -> None:
        self._response_since = since if since is not None else time.perf_counter()
        self._first_audio_emitted = False
        self.barge_in_event.clear()
        self._reset_barge_in()
        self.output_active = True
        self._echo_reported = False
        self.last_stream_audio_bytes = 0
        if self.settings.barge_in_enabled:
            self._queued_speech_waiting()

    async def write_provider_audio(self, payload: bytes) -> None:
        """Pace provider PCM into AudioSocket frames without buffering ahead."""

        if not payload or self.closed:
            return
        for chunk in chunk_pcm(payload, 8000, 20):
            if self.closed or self.barge_in_event.is_set():
                return
            self.writer.write(bytes([TYPE_AUDIO]) + struct.pack("!H", len(chunk)) + chunk)
            if self._echo_filter is not None:
                self._echo_filter.record(chunk)
            await self.writer.drain()
            self._first_audio()
            self.last_stream_audio_bytes += len(chunk)
            await asyncio.sleep(0.020)

    async def finish_provider_output(self, *, interrupted: bool) -> None:
        try:
            if not interrupted and not self.closed:
                await asyncio.sleep(max(0, self.settings.post_tts_guard_ms) / 1000)
        finally:
            self._release_output()

    def _release_output(self) -> None:
        # A caller can begin answering just before playback finishes without
        # reaching the sustained-speech threshold needed to interrupt playback.
        # Hand that onset to the listener instead of discarding the first word.
        self.output_active = False
        if not self.barge_in_event.is_set() and (self._barge_voiced_ms or self._soft_speech):
            self._queue_audio(bytes(self._barge_audio))
        self._reset_barge_in()

    async def speak_stream(self, chunks: AsyncIterator[bytes], *, chunk_count: int = 1, since: float | None = None) -> bool:
        self.last_playback_fraction = 0.0
        self.last_stream_audio_bytes = 0
        self._response_since = since if since is not None else time.perf_counter()
        self._first_audio_emitted = False
        if self.closed:
            return False

        iterator = chunks.__aiter__()

        async def close_iterator() -> None:
            close = getattr(iterator, "aclose", None)
            if close is not None:
                with contextlib.suppress(Exception):
                    await close()

        try:
            current = await anext(iterator)
        except StopAsyncIteration:
            return False
        if not current or self.closed:
            await close_iterator()
            return False

        self.barge_in_event.clear()
        self._reset_barge_in()
        # Switch the reader to barge-in capture before inspecting queued audio.
        # Otherwise speech arriving between that inspection and playback could
        # be cleared and lost.
        self.output_active = True
        if self.settings.barge_in_enabled and self._queued_speech_waiting():
            self.output_active = False
            await close_iterator()
            return True
        await self.clear_audio()
        interrupted = False
        completed_chunks = 0
        current_sent_bytes = 0
        total_chunks = max(1, int(chunk_count))
        try:
            while current:
                current_sent_bytes = 0
                for chunk in chunk_pcm(current, 8000, 20):
                    if self.closed or self.barge_in_event.is_set():
                        interrupted = self.barge_in_event.is_set()
                        break
                    self.writer.write(bytes([TYPE_AUDIO]) + struct.pack("!H", len(chunk)) + chunk)
                    if self._echo_filter is not None:
                        self._echo_filter.record(chunk)
                    await self.writer.drain()
                    self._first_audio()
                    self.last_stream_audio_bytes += len(chunk)
                    current_sent_bytes += len(chunk)
                    self.last_playback_fraction = min(
                        1.0,
                        (completed_chunks + current_sent_bytes / max(1, len(current))) / total_chunks,
                    )
                    await asyncio.sleep(0.020)
                if interrupted or self.closed:
                    break
                completed_chunks += 1
                try:
                    current = await anext(iterator)
                except StopAsyncIteration:
                    break
        finally:
            try:
                if interrupted:
                    await close_iterator()
                if not interrupted and not self.closed:
                    await asyncio.sleep(max(0, self.settings.post_tts_guard_ms) / 1000)
                    interrupted = self.barge_in_event.is_set()
            finally:
                self._release_output()
            if not interrupted and not self.closed:
                self.last_playback_fraction = 1.0
        return interrupted

    async def speak(self, pcm16le: bytes) -> bool:
        async def one_chunk() -> AsyncIterator[bytes]:
            if pcm16le:
                yield pcm16le

        return await self.speak_stream(one_chunk(), chunk_count=1)

    async def utterance(self, *, contact: bool, stage: str = "") -> bytes | None:
        if stage == "email":
            endpoint_ms = self.settings.email_endpoint_silence_ms
        else:
            endpoint_ms = self.settings.contact_endpoint_silence_ms if contact else self.settings.endpoint_silence_ms
        if stage in {"issue", "affected_area", "timing_summary", "source_summary", "safety_summary", "water_condition", "service_detail", "anything_else", "additional_message"}:
            # Narratives need breathing room; short yes/no confirmations still
            # use the faster endpoint, and spelled email retains its own timer.
            endpoint_ms = max(endpoint_ms, getattr(self.settings, "conversation_endpoint_silence_ms", 600))
        self.event("listening_started", stage=stage, endpoint_ms=endpoint_ms)
        initial_timeout = getattr(self.settings, "no_input_timeout_seconds", 12.0)
        preroll_bytes = int(8000 * 2 * getattr(self.settings, "input_preroll_ms", 240) / 1000)
        preroll = bytearray()
        speech = bytearray()
        speaking = False
        speech_ms = 0.0
        silence_ms = 0.0
        idle_media_ms = 0.0
        utterance_media_ms = 0.0
        started = time.monotonic()
        speech_started: float | None = None
        while not self.closed:
            now = time.monotonic()
            if speaking:
                remaining = self.settings.maximum_utterance_seconds - max(
                    now - speech_started, utterance_media_ms / 1000
                )
                timeout = min(2.0, remaining)
            else:
                remaining = initial_timeout - max(now - started, idle_media_ms / 1000)
                timeout = remaining
            if remaining <= 0:
                break
            try:
                frame = await asyncio.wait_for(self.queue.get(), timeout=timeout)
            except asyncio.TimeoutError:
                self.event("capture_ended" if speaking else "no_input", reason="media_timeout", audio_bytes=len(speech))
                return b"" if not speaking else bytes(speech)
            if frame is None:
                return None
            duration_ms = (len(frame) / 2 / 8000) * 1000
            energy = rms(frame)
            voiced = self._voiced(frame)
            if voiced:
                if not speaking:
                    self.event("speech_started")
                    speech_started = time.monotonic()
                    speech.extend(preroll)
                    preroll.clear()
                speaking = True
                silence_ms = 0.0
                speech_ms += duration_ms
                utterance_media_ms += duration_ms
                speech.extend(frame)
            elif speaking:
                silence_ms += duration_ms
                utterance_media_ms += duration_ms
                speech.extend(frame)
                if speech_ms >= self.settings.minimum_speech_ms and silence_ms >= endpoint_ms:
                    break
                if silence_ms >= max(endpoint_ms, 400):
                    # A short "yes" can be below the normal speech minimum.
                    # Give it a little more pause, rather than waiting for the
                    # entire utterance limit. Very brief clicks return to idle.
                    if speech_ms >= min(80, self.settings.minimum_speech_ms):
                        break
                    speaking = False
                    speech_started = None
                    speech.clear()
                    speech_ms = silence_ms = utterance_media_ms = 0.0
            else:
                idle_media_ms += duration_ms
                if preroll_bytes:
                    preroll.extend(frame)
                    if len(preroll) > preroll_bytes:
                        del preroll[: len(preroll) - preroll_bytes]
        self.event("capture_ended" if speech else "no_input", audio_bytes=len(speech),
                   voiced_ms=speech_ms, silence_ms=silence_ms, reason="closed" if self.closed else "endpoint_or_limit")
        return bytes(speech)

    async def close(self) -> None:
        if self._shutdown_started:
            return
        self._shutdown_started = True
        notify_peer = not self.closed
        self.closed = True
        if self.reader_task:
            self.reader_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self.reader_task
        if notify_peer:
            try:
                # Asterisk 20.6 treats bare EOF as a null media frame and can
                # stay inside AudioSocket forever. Explicit protocol termination
                # releases TryExec so AGI can consume the committed action.
                self.writer.write(bytes([TYPE_HANGUP, 0, 0]))
                await asyncio.wait_for(self.writer.drain(), timeout=1.0)
                self.close_reason = "assistant_termination"
                self.event("audiosocket_terminated", outcome="sent")
            except (OSError, asyncio.TimeoutError):
                self.close_reason = "termination_write_failed"
                self.event("audiosocket_termination_failed", level="warning")
        self.writer.close()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self.writer.wait_closed(), timeout=1.0)


class AudioSocketServer:
    def __init__(self, settings: Settings, core: VoiceCore, stt: LocalSTT, tts: LocalTTS, registry: CallRegistry,
                 diagnostics: CallDiagnostics | None = None):
        self.settings = settings
        self.core = core
        self.stt = stt
        self.tts = tts
        self.registry = registry
        self.diagnostics = diagnostics
        self.server: asyncio.AbstractServer | None = None
        self.active_calls = 0
        self.tel_agent_phone = None
        if getattr(settings, "voice_engine", "local") == "tel_agent":
            from app.tel_agent_phone import TelAgentPhoneAgent

            self.tel_agent_phone = TelAgentPhoneAgent(core, stt, core.llm, tts, registry, diagnostics=diagnostics)

    async def start(self) -> None:
        self.server = await asyncio.start_server(self.handle, self.settings.audiosocket_host, self.settings.audiosocket_port)
        logger.info("Floodman AudioSocket listening on %s:%s", self.settings.audiosocket_host, self.settings.audiosocket_port)

    async def stop(self) -> None:
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def _synthesize_reply(self, reply: VoiceReply) -> bytes:
        parts = tuple(part for part in reply.speech_parts if str(part).strip())
        if len(parts) < 2:
            return await self.tts.synthesize(reply.text)
        audio_parts = []
        for index, part in enumerate(parts):
            speed = reply.speech_part_speeds[index] if index < len(reply.speech_part_speeds) else None
            if speed is None:
                audio_parts.append(await self.tts.synthesize(part))
            else:
                audio_parts.append(await self.tts.synthesize(part, speed=speed))
        pause_samples = max(0, int(8000 * reply.pause_between_parts_ms / 1000))
        pause = b"\x00\x00" * pause_samples
        return pause.join(audio_parts)

    @staticmethod
    def _responsive_text_parts(text: str, *, minimum_chars: int = 36, maximum_chars: int = 150) -> tuple[str, ...]:
        """Split long replies at natural boundaries so playback can begin sooner."""
        value = " ".join(str(text or "").split())
        if not value or len(value) <= maximum_chars:
            return (value,) if value else ()

        sentences = [part.strip() for part in re.split(r"(?<=[.!?])\s+", value) if part.strip()]
        units: list[str] = []
        for sentence in sentences:
            if len(sentence) <= maximum_chars:
                units.append(sentence)
                continue
            clauses = [part.strip() for part in re.split(r"(?<=[,;:])\s+", sentence) if part.strip()]
            for clause in clauses:
                words = clause.split()
                current = ""
                for word in words:
                    candidate = f"{current} {word}".strip()
                    if current and len(candidate) > maximum_chars:
                        units.append(current)
                        current = word
                    else:
                        current = candidate
                if current:
                    units.append(current)

        parts: list[str] = []
        current = ""
        for unit in units:
            candidate = f"{current} {unit}".strip()
            if current and len(current) >= minimum_chars:
                parts.append(current)
                current = unit
            elif current and len(candidate) > maximum_chars:
                parts.append(current)
                current = unit
            else:
                current = candidate
        if current:
            parts.append(current)
        return tuple(parts)

    def _reply_synthesis_units(self, reply: VoiceReply) -> tuple[tuple[str, float | None, int], ...]:
        explicit_parts = tuple(part for part in reply.speech_parts if str(part).strip())
        if explicit_parts:
            parts = explicit_parts
            pause_ms = max(0, int(reply.pause_between_parts_ms))
            speeds = reply.speech_part_speeds
        else:
            parts = self._responsive_text_parts(reply.text)
            pause_ms = 0
            speeds = ()
        return tuple(
            (
                str(part).strip(),
                speeds[index] if index < len(speeds) else None,
                pause_ms if index < len(parts) - 1 else 0,
            )
            for index, part in enumerate(parts)
        )

    async def _synthesize_unit(self, text: str, speed: float | None) -> bytes:
        if speed is None:
            return await self.tts.synthesize(text)
        return await self.tts.synthesize(text, speed=speed)

    @staticmethod
    def _observe_background_synthesis(task: asyncio.Task[bytes]) -> None:
        with contextlib.suppress(asyncio.CancelledError, Exception):
            task.result()

    async def _synthesis_stream(
        self, units: tuple[tuple[str, float | None, int], ...]
    ) -> AsyncIterator[bytes]:
        if not units:
            return
        if getattr(self.tts, "streaming", False):
            for text, speed, pause_ms in units:
                async for pcm in self.tts.stream_pcm(text, speed=speed):
                    if pcm:
                        yield pcm
                if pause_ms:
                    yield b"\x00\x00" * max(0, int(8000 * pause_ms / 1000))
            return
        task: asyncio.Task[bytes] | None = asyncio.create_task(self._synthesize_unit(units[0][0], units[0][1]))
        try:
            for index, (_text, _speed, pause_ms) in enumerate(units):
                assert task is not None
                pcm = await task
                next_task = None
                if index + 1 < len(units):
                    next_text, next_speed, _next_pause = units[index + 1]
                    next_task = asyncio.create_task(self._synthesize_unit(next_text, next_speed))
                task = next_task
                if pause_ms:
                    pause_samples = max(0, int(8000 * pause_ms / 1000))
                    pcm += b"\x00\x00" * pause_samples
                if pcm:
                    yield pcm
        finally:
            if task is not None and not task.done():
                # asyncio.to_thread cannot stop the underlying Kokoro call safely.
                # Let it finish under LocalTTS's synthesis lock and consume its result.
                task.add_done_callback(self._observe_background_synthesis)

    async def _speak_reply(self, connection: AudioSocketConnection, reply: VoiceReply, call_uuid: str,
                         *, since: float | None = None) -> bool:
        units = self._reply_synthesis_units(reply)
        started = time.monotonic()
        first_chunk = True

        async def observed_stream() -> AsyncIterator[bytes]:
            nonlocal first_chunk
            async for pcm in self._synthesis_stream(units):
                if first_chunk:
                    logger.info(
                        "call_event call_uuid=%s stage=tts_first_chunk_completed duration_ms=%d audio_bytes=%d chunks=%d",
                        call_uuid,
                        int((time.monotonic() - started) * 1000),
                        len(pcm),
                        len(units),
                    )
                    logger.info("call_event call_uuid=%s stage=first_response_frame", call_uuid)
                    first_chunk = False
                yield pcm

        logger.info("call_event call_uuid=%s stage=tts_started chunks=%d", call_uuid, len(units))
        connection.event("reply_started")
        interrupted = await connection.speak_stream(observed_stream(), chunk_count=len(units), since=since)
        connection.event("reply_completed", interrupted=interrupted, audio_bytes=connection.last_stream_audio_bytes,
                         playback_fraction=connection.last_playback_fraction)
        if not connection.last_stream_audio_bytes and not interrupted and not connection.closed:
            connection.event("no_output_audio", level="warning")
        logger.info(
            "call_event call_uuid=%s stage=response_stream_completed duration_ms=%d audio_bytes=%d interrupted=%s",
            call_uuid,
            int((time.monotonic() - started) * 1000),
            connection.last_stream_audio_bytes,
            interrupted,
        )
        return interrupted

    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if self.tel_agent_phone is not None:
            self.active_calls += 1
            try:
                await self.tel_agent_phone.handle(reader, writer)
            finally:
                self.active_calls -= 1
            return

        connection = AudioSocketConnection(reader, writer, self.settings)
        session = None
        outcome = "caller_hangup"
        call_uuid = ""
        trace_token = None
        peer = writer.get_extra_info("peername")
        logger.info("call_event stage=tcp_accept peer=%s", peer)
        self.active_calls += 1
        try:
            call_uuid = await connection.start()
            logger.info("call_event call_uuid=%s stage=uuid_received", call_uuid)
            metadata = self.registry.read_pre(call_uuid)
            session = self.core.create_session(call_uuid, metadata.get("caller_number", ""), metadata.get("called_number", ""))
            if self.diagnostics is not None:
                connection.trace = self.diagnostics.begin(session.call_id,
                    llm_provider=getattr(self.core.llm, "provider_name", "local-llama"),
                    stt_provider="local-whisper", tts_provider="local-kokoro")
                trace_token = current_trace.set(connection.trace)
            call_started = getattr(self.core, "call_started", None)
            if call_started is not None:
                await call_started(session)
            logger.info(
                "call_event call_uuid=%s stage=session_created call_id=%s channel_id=%s sip_call_id=%s",
                call_uuid,
                session.call_id,
                metadata.get("asterisk_channel_id", ""),
                metadata.get("sip_call_id", ""),
            )
            greeting = self.core.greeting()
            session.defer_assistant_recording = True
            logger.info("call_event call_uuid=%s stage=greeting_synthesis_started", call_uuid)
            greeting_interrupted = await self._speak_reply(
                connection, VoiceReply(text=greeting), call_uuid
            )
            self.core.record_assistant(session, greeting if connection.last_stream_audio_bytes else "", interrupted=greeting_interrupted)
            session.introduction_pending = greeting_interrupted
            logger.info(
                "call_event call_uuid=%s stage=last_greeting_frame interrupted=%s",
                call_uuid,
                greeting_interrupted,
            )
            while not connection.closed:
                if connection.trace is not None:
                    connection.trace.turn += 1
                contact = contact_endpoint_stage(session.state.stage)
                audio = await connection.utterance(contact=contact, stage=session.state.stage)
                capture_ended = time.perf_counter()
                input_stage = ""
                processed_transcript = False
                if audio is None:
                    break
                if not audio:
                    logger.info("call_event call_uuid=%s stage=no_input", call_uuid)
                    reply = await self.core.no_input(session)
                else:
                    logger.info("call_event call_uuid=%s stage=caller_audio_received audio_bytes=%d", call_uuid, len(audio))
                    try:
                        started = time.monotonic()
                        logger.info("call_event call_uuid=%s stage=stt_started", call_uuid)
                        connection.event("stt_started", stage=session.state.stage)
                        transcript = await self.stt.transcribe(audio, 8000, contact=contact)
                        connection.event("stt_completed", duration_ms=(time.monotonic() - started) * 1000, chars=len(transcript))
                        logger.info(
                            "call_event call_uuid=%s stage=stt_completed duration_ms=%d transcript_chars=%d",
                            call_uuid,
                            int((time.monotonic() - started) * 1000),
                            len(transcript),
                        )
                    except Exception as exc:
                        connection.event("stt_failed", level="error", error_type=type(exc).__name__)
                        logger.exception("call_event call_uuid=%s stage=stt_failed", call_uuid)
                        transcript = ""
                    input_stage = session.state.stage
                    processed_transcript = bool(transcript)
                    started = time.monotonic()
                    logger.info("call_event call_uuid=%s stage=voice_core_started", call_uuid)
                    connection.event("processing_started", stage=input_stage)
                    if not transcript and not session.introduction_pending:
                        connection.event("unrecognized_audio", outcome="keep_listening")
                        continue
                    reply = await self.core.process(session, transcript) if transcript else await self.core.no_input(session)
                    connection.event("processing_completed", duration_ms=(time.monotonic() - started) * 1000,
                                     stage=session.state.stage)
                    logger.info(
                        "call_event call_uuid=%s stage=voice_core_completed duration_ms=%d",
                        call_uuid,
                        int((time.monotonic() - started) * 1000),
                    )
                if reply.wait_for_caller:
                    continue
                response_interrupted = await self._speak_reply(connection, reply, call_uuid, since=capture_ended)
                self.core.record_assistant(session, reply.text if connection.last_stream_audio_bytes else "", interrupted=response_interrupted)
                if response_interrupted and reply.text.startswith((self.core.greeting(), "You're through to Floodman. I'm Avery, the digital assistant.")):
                    session.introduction_pending = True
                logger.info(
                    "call_event call_uuid=%s stage=last_response_frame interrupted=%s playback_fraction=%.3f",
                    call_uuid,
                    response_interrupted,
                    connection.last_playback_fraction,
                )
                if response_interrupted and processed_transcript and not reply.transfer_number and not reply.end_call:
                    note_interrupted = getattr(self.core, "note_prompt_interrupted", None)
                    if note_interrupted is not None:
                        note_interrupted(
                            session,
                            previous_stage=input_stage,
                            playback_fraction=connection.last_playback_fraction,
                        )
                if reply.transfer_number:
                    self.registry.write_action(call_uuid, "transfer", reply.transfer_number, "assistant_transfer")
                    connection.event("transfer_requested", outcome="action_saved")
                    outcome = "transfer"
                    break
                if reply.end_call:
                    if response_interrupted:
                        connection.event("farewell_interrupted", outcome="keep_listening")
                        continue
                    finalize = getattr(self.core, "finalize_completion", None)
                    if finalize is not None:
                        await finalize(session)
                    outcome = "completed" if call_completed(session) else "no_input"
                    action = "completed" if call_completed(session) else "fallback_callback"
                    self.registry.write_action(call_uuid, action, "", outcome)
                    break
        except Exception as exc:
            connection.event("call_failed", level="error", error_type=type(exc).__name__)
            logger.exception("call_event call_uuid=%s stage=voice_core_failed", call_uuid or "unknown")
            if call_uuid:
                self.registry.write_action(call_uuid, "technical_failure", "", "voice_core_error")
            outcome = "error"
        finally:
            try:
                if session:
                    await self.core.disconnect(session, outcome)
            finally:
                await connection.close()
                connection.event("call_ended", outcome=outcome, reason=connection.close_reason,
                                 dropped_frames=connection.dropped_frames)
                logger.info(
                    "call_event call_uuid=%s stage=socket_closed outcome=%s reason=%s",
                    call_uuid or "unknown", outcome, connection.close_reason,
                )
                self.active_calls = max(0, self.active_calls - 1)
                if trace_token is not None:
                    current_trace.reset(trace_token)
