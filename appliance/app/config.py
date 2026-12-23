from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse
from app.model_profile import select_primary_model


def _bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def _csv(name: str, default: str = "") -> tuple[str, ...]:
    return tuple(v.strip() for v in os.getenv(name, default).split(",") if v.strip())


def _voice_settings(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        return value if isinstance(value, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _number(value: object, default: float) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _voice_name(value: object, default: str) -> str:
    candidate = str(value or "").strip()
    pattern = r"(?:af|am|bf|bm)_[a-z0-9_]{1,60}"
    fallback = default if re.fullmatch(pattern, default) else "af_heart"
    return candidate if re.fullmatch(pattern, candidate) else fallback


@dataclass(frozen=True, slots=True)
class SipTarget:
    host: str
    port: int
    transport: str | None = None

    @property
    def host_literal(self) -> str:
        return f"[{self.host}]" if ":" in self.host else self.host

    @property
    def authority(self) -> str:
        return f"{self.host_literal}:{self.port}"

    @property
    def contact_uri(self) -> str:
        parameter = f";transport={self.transport}" if self.transport else ""
        return f"sip:{self.authority}{parameter}"


def parse_sip_target(value: str, default_port: int = 5060) -> SipTarget:
    """Parse a SIP host or URI once, without ever appending a duplicate port."""
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("SIP server is empty")
    if any(character.isspace() for character in raw):
        raise ValueError("SIP server must not contain whitespace")
    if not 1 <= int(default_port) <= 65535:
        raise ValueError("SIP port must be between 1 and 65535")

    scheme = ""
    match = re.match(r"^(sips?):", raw, flags=re.IGNORECASE)
    if match:
        scheme = match.group(1).lower()
        raw = raw[match.end() :]
    elif "://" in raw:
        raise ValueError("SIP server scheme must be sip: or sips:")
    if raw.startswith("//") or any(character in raw for character in "/?#"):
        raise ValueError("SIP server must not contain a path, query, or fragment")
    if "@" in raw:
        raise ValueError("SIP_SERVER must not contain a user part")

    target, separator, parameter_text = raw.partition(";")
    transport: str | None = "tls" if scheme == "sips" else None
    if separator:
        for parameter in parameter_text.split(";"):
            name, equals, parameter_value = parameter.partition("=")
            if name.lower() != "transport" or not equals:
                raise ValueError(f"Unsupported SIP URI parameter: {name or 'empty'}")
            candidate = parameter_value.lower()
            if candidate not in {"udp", "tcp", "tls"}:
                raise ValueError("SIP transport must be udp, tcp, or tls")
            if transport and transport != candidate:
                raise ValueError("sips: URI cannot specify a non-TLS transport")
            transport = candidate

    host = ""
    port = int(default_port)
    if target.startswith("["):
        bracketed = re.fullmatch(r"\[([^]]+)](?::([0-9]+))?", target)
        if not bracketed:
            raise ValueError("Malformed bracketed IPv6 SIP server")
        host = bracketed.group(1)
        try:
            ipaddress.IPv6Address(host)
        except ValueError as exc:
            raise ValueError("Invalid IPv6 SIP server") from exc
        if bracketed.group(2):
            port = int(bracketed.group(2))
    else:
        try:
            address = ipaddress.ip_address(target)
        except ValueError:
            if target.count(":") > 1:
                raise ValueError("Malformed SIP server or duplicate port")
            if ":" in target:
                host, port_text = target.rsplit(":", 1)
                if not port_text.isdigit():
                    raise ValueError("SIP port must be numeric")
                port = int(port_text)
            else:
                host = target
            if not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?", host):
                raise ValueError("Invalid SIP hostname")
        else:
            host = str(address)

    if not host:
        raise ValueError("SIP host is empty")
    if not 1 <= port <= 65535:
        raise ValueError("SIP port must be between 1 and 65535")
    return SipTarget(host=host, port=port, transport=transport)


@dataclass(slots=True)
class Settings:
    data_dir: Path
    config_dir: Path
    knowledge_dir: Path
    model_dir: Path
    cache_dir: Path
    runtime_dir: Path
    log_dir: Path
    push_dir: Path
    voice_settings_path: Path
    email_settings_path: Path

    web_host: str
    web_port: int
    admin_token: str
    internal_token: str
    public_base_url: str
    trusted_hosts: tuple[str, ...]
    session_hours: int
    web_push_subject: str

    email_enabled: bool
    smtp_host: str
    smtp_port: int
    smtp_security: str
    smtp_username: str
    smtp_password: str
    smtp_from_email: str
    smtp_from_name: str
    smtp_timeout_seconds: float

    database_path: Path
    service_area_path: Path

    audiosocket_host: str
    audiosocket_port: int
    voice_engine: str
    primary_model_profile: str
    primary_model_path: Path
    local_ai_device: str
    local_ai_only: bool
    local_voice_stack: str
    local_trial_dir: Path
    pocket_voice: str
    pocket_speed: float
    pocket_threads: int
    sherpa_threads: int
    sherpa_whisper_fallback: bool
    silero_threshold: float
    llama_base_url: str
    llama_api_key: str
    llama_model_alias: str
    llama_timeout_seconds: float

    faster_whisper_model: str
    faster_whisper_device: str
    faster_whisper_compute_type: str
    faster_whisper_threads: int

    kokoro_model_path: Path
    kokoro_voices_path: Path
    kokoro_voice: str
    kokoro_speed: float
    kokoro_threads: int
    email_readback_speed: float
    tts_cache_enabled: bool

    endpoint_silence_ms: int
    conversation_endpoint_silence_ms: int
    contact_endpoint_silence_ms: int
    email_endpoint_silence_ms: int
    minimum_speech_ms: int
    maximum_utterance_seconds: float
    no_input_timeout_seconds: float
    input_preroll_ms: int
    call_slow_response_ms: int
    post_call_briefings_enabled: bool
    briefing_backend: str
    briefing_ollama_url: str
    briefing_llama_url: str
    briefing_api_key: str
    briefing_model: str
    briefing_threads: int
    briefing_timeout_seconds: float
    post_tts_guard_ms: int
    vad_energy_threshold: int
    barge_in_enabled: bool
    barge_in_min_speech_ms: int
    barge_in_energy_threshold: int
    barge_in_preroll_ms: int
    barge_in_vad_threshold: float
    barge_in_max_gap_ms: int
    barge_in_echo_suppression: bool
    barge_in_resume_ms: int

    sip_mode: str
    sip_server: str
    sip_port: int
    sip_transport: str
    sip_tls_cert_file: Path
    sip_tls_key_file: Path
    sip_username: str
    sip_password: str
    sip_from_user: str
    sip_from_domain: str
    sip_match_addresses: tuple[str, ...]
    sip_outbound_proxy: str
    sip_local_net: str
    sip_public_ip: str

    twilio_phone_number: str
    outbound_caller_id_number: str
    live_transfer_number: str
    emergency_transfer_number: str
    billing_transfer_number: str
    estimating_transfer_number: str

    team_sms_enabled: bool
    team_alert_numbers: tuple[str, ...]
    estimating_alert_numbers: tuple[str, ...]
    emergency_alert_numbers: tuple[str, ...]
    billing_alert_numbers: tuple[str, ...]
    support_alert_numbers: tuple[str, ...]
    callback_sla_hours: int

    twilio_account_sid: str
    twilio_auth_token: str
    twilio_api_key: str
    twilio_api_key_secret: str
    twilio_messaging_service_sid: str
    twilio_sms_from_number: str

    business_suite_events_enabled: bool
    business_suite_events_url: str
    business_suite_public_url: str
    business_suite_hmac_keys: str
    business_suite_organization_id: str
    business_suite_workspace_id: str
    business_suite_timeout_seconds: float

    log_level: str
    app_name: str = "Floodman Voice Appliance"
    timezone: str = "America/Detroit"
    voice_llm_provider: str = "auto"
    xai_api_key: str = field(default="", repr=False)
    xai_model: str = "grok-4.3"
    xai_timeout_seconds: float = 4.0
    xai_reasoning_effort: str = "none"
    xai_local_fallback: bool = False
    grok_account_executable: Path | None = None
    grok_account_home: Path | None = None
    grok_account_model: str = "grok-4.3"
    grok_account_timeout_seconds: float = 4.0
    grok_account_local_fallback: bool = False
    guided_intake: bool = False

    @classmethod
    def from_env(cls) -> "Settings":
        data = Path(os.getenv("DATA_DIR", "/home/container/data"))
        config = Path(os.getenv("CONFIG_DIR", "/opt/floodman/config"))
        knowledge = Path(os.getenv("KNOWLEDGE_DIR", data / "knowledge"))
        models = Path(os.getenv("MODEL_DIR", data / "models"))
        runtime = Path(os.getenv("RUNTIME_DIR", data / "runtime"))
        cache = Path(os.getenv("CACHE_DIR", data / "cache"))
        logs = Path(os.getenv("LOG_DIR", data / "logs"))
        push = Path(os.getenv("PUSH_DIR", data / "push"))
        voice_settings_path = Path(os.getenv("VOICE_SETTINGS_PATH", data / "voice-settings.json"))
        email_settings_path = data / "email-settings.json"
        voice_settings = _voice_settings(voice_settings_path)
        for path in (data, knowledge, models, runtime, cache, logs, push):
            path.mkdir(parents=True, exist_ok=True)

        admin = os.getenv("ADMIN_TOKEN", "").strip() or secrets.token_urlsafe(32)
        internal = os.getenv("INTERNAL_TOKEN", "").strip() or secrets.token_urlsafe(32)
        public_base_url = os.getenv("PUBLIC_BASE_URL", "http://127.0.0.1:8002").rstrip("/")
        public_host = urlparse(public_base_url).hostname or ""
        trusted_default = ",".join(value for value in ("localhost", "127.0.0.1", public_host) if value)
        voice_engine = os.getenv("VOICE_ENGINE", "tel_agent").strip().lower().replace("-", "_")
        if voice_engine not in {"local", "tel_agent"}:
            raise ValueError("VOICE_ENGINE must be local or tel_agent")
        local_ai_device = os.getenv("LOCAL_AI_DEVICE", "cpu").strip().lower()
        if local_ai_device not in {"cpu", "cuda"}:
            raise ValueError("LOCAL_AI_DEVICE must be cpu or cuda")
        local_only_value = os.getenv("LOCAL_AI_ONLY", "true").strip().lower()
        if local_only_value not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ValueError("LOCAL_AI_ONLY must be true or false")
        voice_llm_provider = os.getenv("VOICE_LLM_PROVIDER", "auto").strip().lower()
        if voice_llm_provider not in {"auto", "local", "xai", "grok_account"}:
            raise ValueError("VOICE_LLM_PROVIDER must be auto, local, xai, or grok_account")
        if voice_llm_provider == "grok_account" and local_only_value in {"1", "true", "yes", "on"}:
            raise ValueError("VOICE_LLM_PROVIDER=grok_account requires LOCAL_AI_ONLY=false")
        xai_api_key = os.getenv("XAI_API_KEY", "").strip()
        if voice_llm_provider == "xai":
            if local_only_value in {"1", "true", "yes", "on"}:
                raise ValueError("VOICE_LLM_PROVIDER=xai requires LOCAL_AI_ONLY=false")
            if not xai_api_key:
                raise ValueError("VOICE_LLM_PROVIDER=xai requires XAI_API_KEY")
        xai_model = os.getenv("XAI_MODEL", "grok-4.3").strip()
        if not xai_model:
            raise ValueError("XAI_MODEL must not be empty")
        xai_reasoning_effort = os.getenv("XAI_REASONING_EFFORT", "none").strip().lower()
        if xai_reasoning_effort not in {"none", "low", "medium", "high"}:
            raise ValueError("XAI_REASONING_EFFORT must be none, low, medium, or high")
        if xai_model.lower().startswith("grok-4.7") and xai_reasoning_effort == "none":
            raise ValueError("Grok 4.7 requires XAI_REASONING_EFFORT=low, medium, or high")
        fallback_value = os.getenv("XAI_LOCAL_FALLBACK", "false").strip().lower()
        if fallback_value not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ValueError("XAI_LOCAL_FALLBACK must be true or false")
        xai_timeout = _float("XAI_TIMEOUT_SECONDS", 4.0)
        if not math.isfinite(xai_timeout):
            raise ValueError("XAI_TIMEOUT_SECONDS must be finite")
        grok_executable = Path(os.getenv("GROK_ACCOUNT_EXECUTABLE", "").strip() or
                               data / "tools" / "grok" / "bin" / ("grok.exe" if os.name == "nt" else "grok"))
        grok_home = Path(os.getenv("GROK_ACCOUNT_HOME", "").strip() or data / "grok-account")
        if not grok_home.resolve().is_relative_to(data.resolve()):
            raise ValueError("GROK_ACCOUNT_HOME must stay under DATA_DIR")
        grok_model = os.getenv("GROK_ACCOUNT_MODEL", "grok-4.3").strip()
        if not grok_model or len(grok_model) > 200 or any(ord(char) < 32 for char in grok_model):
            raise ValueError("GROK_ACCOUNT_MODEL must contain a model name")
        grok_timeout = _float("GROK_ACCOUNT_TIMEOUT_SECONDS", 4.0)
        if not math.isfinite(grok_timeout):
            raise ValueError("GROK_ACCOUNT_TIMEOUT_SECONDS must be finite")
        grok_fallback = os.getenv("GROK_ACCOUNT_LOCAL_FALLBACK", "false").strip().lower()
        if grok_fallback not in {"1", "true", "yes", "on", "0", "false", "no", "off"}:
            raise ValueError("GROK_ACCOUNT_LOCAL_FALLBACK must be true or false")
        primary_model = select_primary_model(models)
        local_voice_stack = os.getenv("LOCAL_VOICE_STACK", "standard").strip().lower()
        if local_voice_stack not in {"standard", "streaming_trial"}:
            raise ValueError("LOCAL_VOICE_STACK must be standard or streaming_trial")
        streaming_model_allowed = local_only_value in {"1", "true", "yes", "on"} or voice_llm_provider == "grok_account"
        if local_voice_stack == "streaming_trial" and (voice_engine != "tel_agent" or not streaming_model_allowed or local_ai_device != "cpu"):
            raise ValueError("The streaming trial requires tel_agent, CPU, and LOCAL_AI_ONLY=true or VOICE_LLM_PROVIDER=grok_account")
        if local_voice_stack == "streaming_trial" and any(not path.resolve().is_relative_to(data.resolve()) for path in (models, cache)):
            raise ValueError("Streaming trial models and caches must stay under DATA_DIR")
        if local_voice_stack == "streaming_trial" and os.getenv("FASTER_WHISPER_MODEL", "small.en") != "small.en":
            raise ValueError("The streaming trial pins the small.en Whisper contact model")
        briefing_backend = os.getenv("BRIEFING_BACKEND", "primary").strip().lower()
        if briefing_backend not in {"primary", "ollama", "local_api"}:
            raise ValueError("BRIEFING_BACKEND must be primary, ollama, or local_api")
        return cls(
            data_dir=data,
            config_dir=config,
            knowledge_dir=knowledge,
            model_dir=models,
            cache_dir=cache,
            runtime_dir=runtime,
            log_dir=logs,
            push_dir=push,
            voice_settings_path=voice_settings_path,
            email_settings_path=email_settings_path,
            web_host=os.getenv("WEB_HOST", "0.0.0.0"),
            web_port=_int("WEB_PORT", 8002),
            admin_token=admin,
            internal_token=internal,
            public_base_url=public_base_url,
            trusted_hosts=_csv("TRUSTED_HOSTS", trusted_default),
            session_hours=max(1, min(_int("SESSION_HOURS", 12), 168)),
            web_push_subject=os.getenv("WEB_PUSH_SUBJECT", "mailto:notifications@oninetwork.com").strip(),
            email_enabled=_bool("FLOODMAN_EMAIL_ENABLED", False),
            smtp_host=os.getenv("SMTP_HOST", "").strip(),
            smtp_port=max(1, min(_int("SMTP_PORT", 587), 65535)),
            smtp_security=os.getenv("SMTP_SECURITY", "starttls").strip().lower(),
            smtp_username=os.getenv("SMTP_USERNAME", "").strip(),
            smtp_password=os.getenv("SMTP_PASSWORD", ""),
            smtp_from_email=os.getenv("SMTP_FROM_EMAIL", "").strip(),
            smtp_from_name=os.getenv("SMTP_FROM_NAME", "Floodman Call Center").strip(),
            smtp_timeout_seconds=max(3.0, min(_float("SMTP_TIMEOUT_SECONDS", 10.0), 30.0)),
            database_path=Path(os.getenv("DATABASE_PATH", data / "floodman.db")),
            service_area_path=Path(os.getenv("SERVICE_AREA_PATH", data / "service_area.yaml")),
            audiosocket_host=os.getenv("AUDIOSOCKET_HOST", "127.0.0.1"),
            audiosocket_port=_int("AUDIOSOCKET_PORT", 8090),
            voice_engine=voice_engine,
            primary_model_profile=primary_model.profile,
            primary_model_path=primary_model.path,
            local_ai_device=local_ai_device,
            local_ai_only=local_only_value in {"1", "true", "yes", "on"},
            local_voice_stack=local_voice_stack,
            local_trial_dir=models / "local-trial",
            pocket_voice=os.getenv("POCKET_VOICE", "alba").strip(),
            pocket_speed=max(0.75, min(_float("POCKET_SPEED", 1.0), 1.25)),
            pocket_threads=max(1, min(_int("POCKET_THREADS", 2), 4)),
            sherpa_threads=max(1, min(_int("SHERPA_THREADS", 2), 4)),
            sherpa_whisper_fallback=_bool("SHERPA_WHISPER_FALLBACK", True),
            silero_threshold=max(0.1, min(_float("SILERO_THRESHOLD", 0.5), 0.95)),
            llama_base_url=os.getenv("LLAMA_BASE_URL", "http://127.0.0.1:8081/v1").rstrip("/"),
            llama_api_key=os.getenv("LLAMA_API_KEY", "floodman-local"),
            llama_model_alias=primary_model.alias,
            llama_timeout_seconds=_float("LLAMA_TIMEOUT_SECONDS", 8.0),
            faster_whisper_model=os.getenv("FASTER_WHISPER_MODEL", "small.en"),
            faster_whisper_device=os.getenv("FASTER_WHISPER_DEVICE", "cpu"),
            faster_whisper_compute_type=os.getenv("FASTER_WHISPER_COMPUTE_TYPE", "int8"),
            faster_whisper_threads=max(1, _int("FASTER_WHISPER_THREADS", min(4, os.cpu_count() or 4))),
            kokoro_model_path=Path(os.getenv("KOKORO_MODEL_PATH", models / "kokoro" / "kokoro-v1.0.onnx")),
            kokoro_voices_path=Path(os.getenv("KOKORO_VOICES_PATH", models / "kokoro" / "voices-v1.0.bin")),
            kokoro_voice=_voice_name(voice_settings.get("voice"), os.getenv("KOKORO_VOICE", "af_heart")),
            kokoro_speed=max(0.75, min(_number(voice_settings.get("speed"), _float("KOKORO_SPEED", 0.90)), 1.25)),
            kokoro_threads=max(1, _int("KOKORO_THREADS", 2)),
            email_readback_speed=max(0.75, min(_float("EMAIL_READBACK_SPEED", 1.0), 1.0)),
            tts_cache_enabled=_bool("TTS_CACHE_ENABLED", True),
            endpoint_silence_ms=_int("ENDPOINT_SILENCE_MS", 300),
            conversation_endpoint_silence_ms=max(300, min(_int("CONVERSATION_ENDPOINT_SILENCE_MS", 600), 2000)),
            contact_endpoint_silence_ms=_int("CONTACT_ENDPOINT_SILENCE_MS", 650),
            email_endpoint_silence_ms=max(1000, min(_int("EMAIL_ENDPOINT_SILENCE_MS", 1600), 3000)),
            minimum_speech_ms=_int("MINIMUM_SPEECH_MS", 160),
            maximum_utterance_seconds=_float("MAXIMUM_UTTERANCE_SECONDS", 25.0),
            no_input_timeout_seconds=max(2.0, min(_float("NO_INPUT_TIMEOUT_SECONDS", 12.0), 60.0)),
            input_preroll_ms=max(0, min(_int("INPUT_PREROLL_MS", 240), 1000)),
            call_slow_response_ms=max(100, min(_int("CALL_SLOW_RESPONSE_MS", 2000), 30000)),
            post_call_briefings_enabled=_bool("POST_CALL_BRIEFINGS_ENABLED", False),
            briefing_backend=briefing_backend,
            briefing_ollama_url=os.getenv("BRIEFING_OLLAMA_URL", "http://127.0.0.1:11434").strip(),
            briefing_llama_url=os.getenv("BRIEFING_LLAMA_URL", "http://127.0.0.1:8082/v1").strip(),
            briefing_api_key=os.getenv("BRIEFING_API_KEY", "").strip() or os.getenv("LLAMA_API_KEY", "floodman-local"),
            briefing_model=(primary_model.alias if briefing_backend == "primary" else
                            os.getenv("BRIEFING_MODEL", "floodman-deckard:40b-q4_k_m").strip()),
            briefing_threads=max(1, min(_int("BRIEFING_THREADS", 4), 16)),
            briefing_timeout_seconds=max(5.0, min(_float("BRIEFING_TIMEOUT_SECONDS", 120.0), 300.0)),
            post_tts_guard_ms=_int("POST_TTS_GUARD_MS", 120),
            vad_energy_threshold=_int("VAD_ENERGY_THRESHOLD", 325),
            barge_in_enabled=_bool("BARGE_IN_ENABLED", True),
            barge_in_min_speech_ms=max(80, min(_int("BARGE_IN_MIN_SPEECH_MS", 320 if local_voice_stack == "streaming_trial" else 160), 1000)),
            barge_in_energy_threshold=max(100, min(_int("BARGE_IN_ENERGY_THRESHOLD", 500 if local_voice_stack == "streaming_trial" else 325), 5000)),
            barge_in_preroll_ms=max(0, min(_int("BARGE_IN_PREROLL_MS", 240), 1000)),
            barge_in_vad_threshold=max(.5, min(_float("BARGE_IN_VAD_THRESHOLD", .75), .99)),
            barge_in_max_gap_ms=max(20, min(_int("BARGE_IN_MAX_GAP_MS", 60), 200)),
            barge_in_echo_suppression=_bool("BARGE_IN_ECHO_SUPPRESSION", local_voice_stack == "streaming_trial"),
            barge_in_resume_ms=max(200, min(_int("BARGE_IN_RESUME_MS", 800), 3000)),
            sip_mode=os.getenv("SIP_MODE", "twilio").strip().lower(),
            sip_server=os.getenv("SIP_SERVER", "").strip(),
            sip_port=_int("SIP_PORT", 5060),
            sip_transport=os.getenv("SIP_TRANSPORT", "udp").strip().lower(),
            sip_tls_cert_file=Path(os.getenv("SIP_TLS_CERT_FILE", str(data / "asterisk/keys/server.crt"))),
            sip_tls_key_file=Path(os.getenv("SIP_TLS_KEY_FILE", str(data / "asterisk/keys/server.key"))),
            sip_username=os.getenv("SIP_USERNAME", "").strip(),
            sip_password=os.getenv("SIP_PASSWORD", "").strip(),
            sip_from_user=os.getenv("SIP_FROM_USER", "").strip(),
            sip_from_domain=os.getenv("SIP_FROM_DOMAIN", "").strip(),
            # Twilio's published signaling gateways, checked 2026-11-04.
            # https://www.twilio.com/docs/sip-trunking/ip-addresses
            sip_match_addresses=_csv("SIP_MATCH_ADDRESSES", "54.172.60.0/30,54.244.51.0/30,54.171.127.192/30,35.156.191.128/30,54.65.63.192/30,54.169.127.128/30,54.252.254.64/30,177.71.206.192/30"),
            sip_outbound_proxy=os.getenv("SIP_OUTBOUND_PROXY", "").strip(),
            sip_local_net=os.getenv("SIP_LOCAL_NET", "172.16.0.0/12").strip(),
            sip_public_ip=os.getenv("PUBLIC_IP", "").strip(),
            twilio_phone_number=os.getenv("TWILIO_PHONE_NUMBER", "").strip(),
            outbound_caller_id_number=os.getenv("OUTBOUND_CALLER_ID_NUMBER", "").strip(),
            live_transfer_number=os.getenv("FLOODMAN_LIVE_NUMBER", "").strip(),
            emergency_transfer_number=os.getenv("FLOODMAN_EMERGENCY_NUMBER", "").strip(),
            billing_transfer_number=os.getenv("FLOODMAN_BILLING_NUMBER", "").strip(),
            estimating_transfer_number=os.getenv("FLOODMAN_ESTIMATING_NUMBER", "").strip(),
            team_sms_enabled=_bool("FLOODMAN_TEAM_SMS_ENABLED", True),
            team_alert_numbers=_csv("FLOODMAN_TEAM_ALERT_NUMBERS"),
            estimating_alert_numbers=_csv("FLOODMAN_ESTIMATING_ALERT_NUMBERS"),
            emergency_alert_numbers=_csv("FLOODMAN_EMERGENCY_ALERT_NUMBERS"),
            billing_alert_numbers=_csv("FLOODMAN_BILLING_ALERT_NUMBERS"),
            support_alert_numbers=_csv("FLOODMAN_SUPPORT_ALERT_NUMBERS"),
            callback_sla_hours=max(1, _int("FLOODMAN_CALLBACK_SLA_HOURS", 24)),
            twilio_account_sid=os.getenv("TWILIO_ACCOUNT_SID", "").strip(),
            twilio_auth_token=os.getenv("TWILIO_AUTH_TOKEN", "").strip(),
            twilio_api_key=os.getenv("TWILIO_API_KEY", "").strip(),
            twilio_api_key_secret=os.getenv("TWILIO_API_KEY_SECRET", "").strip(),
            twilio_messaging_service_sid=os.getenv("TWILIO_MESSAGING_SERVICE_SID", "").strip(),
            twilio_sms_from_number=os.getenv("TWILIO_SMS_FROM_NUMBER", "").strip(),
            business_suite_events_enabled=_bool("BUSINESS_SUITE_EVENTS_ENABLED", False),
            business_suite_events_url=os.getenv(
                "BUSINESS_SUITE_EVENTS_URL",
                "http://127.0.0.1:9004/webhooks/ai-calling/deterministic",
            ).strip(),
            business_suite_public_url=os.getenv(
                "BUSINESS_SUITE_PUBLIC_URL",
                "https://floodman.oninetwork.com",
            ).strip().rstrip("/"),
            business_suite_hmac_keys=os.getenv("AI_CALLING_HMAC_KEYS", "").strip(),
            business_suite_organization_id=os.getenv("BUSINESS_SUITE_ORGANIZATION_ID", "").strip(),
            business_suite_workspace_id=os.getenv("BUSINESS_SUITE_WORKSPACE_ID", "").strip(),
            business_suite_timeout_seconds=max(
                1.0,
                min(_float("BUSINESS_SUITE_TIMEOUT_SECONDS", 5.0), 20.0),
            ),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
            voice_llm_provider=voice_llm_provider,
            xai_api_key=xai_api_key,
            xai_model=xai_model,
            xai_timeout_seconds=max(0.2, min(xai_timeout, 15.0)),
            xai_reasoning_effort=xai_reasoning_effort,
            xai_local_fallback=fallback_value in {"1", "true", "yes", "on"},
            grok_account_executable=grok_executable,
            grok_account_home=grok_home,
            grok_account_model=grok_model,
            grok_account_timeout_seconds=max(0.2, min(grok_timeout, 15.0)),
            grok_account_local_fallback=grok_fallback in {"1", "true", "yes", "on"},
            guided_intake=_bool("FLOODMAN_GUIDED_INTAKE", False),
        )

    @property
    def local_llm_enabled(self) -> bool:
        if self.post_call_briefings_enabled and self.briefing_backend == "primary":
            return True
        if self.voice_llm_provider == "xai":
            return self.xai_local_fallback
        if self.voice_llm_provider == "grok_account":
            return self.grok_account_local_fallback
        return True

    @property
    def llm_model_path(self) -> Path:
        return self.primary_model_path

    @property
    def twilio_sms_configured(self) -> bool:
        auth = bool(self.twilio_account_sid and (self.twilio_auth_token or (self.twilio_api_key and self.twilio_api_key_secret)))
        sender = bool(self.twilio_messaging_service_sid or self.twilio_sms_from_number)
        return self.team_sms_enabled and auth and sender
