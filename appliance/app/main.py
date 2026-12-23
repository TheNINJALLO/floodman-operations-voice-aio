from __future__ import annotations

import asyncio
import io
import json
import logging
import math
import re
import sqlite3
import time
import uuid
import wave
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlencode, urlparse

from fastapi import Cookie, FastAPI, Form, Header, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.audiosocket import AudioSocketServer
from app.auth import AuthManager, Principal
from app.business import BusinessDirectory
from app.briefings import PostCallBriefings
from app.config import Settings
from app.conversation import QUESTIONS
from app.call_diagnostics import CallDiagnostics, FEEDBACK_CATEGORIES, diagnostic_report, summary as diagnostic_summary
from app.call_quality import quality_report
from app.db import Database
from app.emailer import normalize_user_email
from app.knowledge import KnowledgeBase
from app.llm import LocalLLM
from app.grok import GrokLLM
from app.grok_account import GrokAccountLLM
from app.learning import Learning
from app.learning_provider import SourceError
from app.notifications import TeamNotifier
from app.registry import CallRegistry
from app.sms_consent import SMS_DISCLOSURE, SMS_DISCLOSURE_VERSION, normalize_sms_phone
from app.simulation import SimulationNotifier
from app.stt import LocalSTT
from app.suite_bridge import BusinessSuiteBridge
from app.tel_agent_runtime import TelAgentLLM, TelAgentSTT, TelAgentTTS
from app.tts import LocalTTS
from app.voice_core import CallSession, VoiceCore

settings = Settings.from_env()
logging.basicConfig(level=getattr(logging, settings.log_level, logging.INFO), format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
templates = Jinja2Templates(directory=str(PROJECT_ROOT / "templates"))


class SimulatorRequest(BaseModel):
    call_uuid: str = Field(default="", max_length=80)
    text: str = Field(max_length=4000)
    reset: bool = False


class PushSubscriptionRequest(BaseModel):
    endpoint: str = Field(min_length=10, max_length=4096)
    keys: dict[str, str]


class VoicePreviewRequest(BaseModel):
    voice: str = Field(min_length=3, max_length=64)
    speed: float = Field(ge=0.75, le=1.25)
    text: str = Field(min_length=1, max_length=240)


class Runtime:
    def __init__(self):
        self.database = Database(settings.database_path)
        self.auth = AuthManager(self.database, settings.admin_token, settings.session_hours)
        self.business = BusinessDirectory(settings.service_area_path)
        self.knowledge = KnowledgeBase(settings.knowledge_dir)
        if settings.voice_engine == "tel_agent":
            self.llm = TelAgentLLM(settings)
            if settings.local_voice_stack == "streaming_trial":
                from app.streaming_stt import StreamingLocalSTT
                from app.pocket_tts import PocketTTS
                self.stt = StreamingLocalSTT(settings)
                self.tts = PocketTTS(settings)
            else:
                self.stt = TelAgentSTT(settings)
                self.tts = TelAgentTTS(settings)
        else:
            self.llm = LocalLLM(settings)
            self.stt = LocalSTT(settings)
            self.tts = LocalTTS(settings)
        if settings.voice_llm_provider == "xai":
            self.llm = GrokLLM(settings)
        elif settings.voice_llm_provider == "grok_account":
            self.llm = GrokAccountLLM(settings)
        self.registry = CallRegistry(settings.runtime_dir)
        self.notifier = TeamNotifier(settings, self.database)
        self.suite_bridge = BusinessSuiteBridge(settings, self.database)
        self.briefings = PostCallBriefings(settings, self.database, lambda: self.audio.active_calls)
        self.core = VoiceCore(
            settings,
            self.database,
            self.business,
            self.knowledge,
            self.llm,
            self.notifier,
            self.suite_bridge,
            self.briefings,
        )
        self.simulator_core = VoiceCore(
            settings, self.database, self.business, self.knowledge, self.llm, SimulationNotifier(),
        )
        self.call_diagnostics = CallDiagnostics(self.database, settings)
        self.audio = AudioSocketServer(settings, self.core, self.stt, self.tts, self.registry, self.call_diagnostics)
        try:
            self.learning = Learning(settings, self.database, lambda: self.audio.active_calls)
        except (OSError, sqlite3.Error):
            self.learning = None
            logger.warning('Learning storage unavailable; live calls remain available')
        self.simulators: dict[str, CallSession] = {}
        self.ready = False

    async def start(self) -> None:
        await self.stt.start()
        await self.tts.start()
        if not await self.llm.health():
            if settings.voice_llm_provider in {"xai", "grok_account"}:
                logger.warning("Grok unavailable at startup; approved call responses remain available")
            else:
                raise RuntimeError("Local llama.cpp API is not ready")
        await self.tts.warm(self.core.warm_phrases())
        await self.call_diagnostics.start()
        await self.audio.start()
        await self.suite_bridge.start()
        await self.briefings.start()
        if self.learning is not None:
            await self.learning.start()
        self.ready = True

    async def stop(self) -> None:
        self.ready = False
        if self.learning is not None:
            await self.learning.stop()
        await self.audio.stop()
        await self.briefings.stop()
        await self.suite_bridge.stop()
        await self.notifier.stop()
        await self.call_diagnostics.stop()


runtime = Runtime()


@asynccontextmanager
async def lifespan(_: FastAPI):
    await runtime.start()
    yield
    await runtime.stop()


app = FastAPI(title=settings.app_name, version="0.2.0", lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.trusted_hosts) or ["*"])
app.mount("/static", StaticFiles(directory=str(PROJECT_ROOT / "static")), name="static")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    response.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; media-src 'self' blob:; worker-src 'self'; manifest-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'",
    )
    if request.url.scheme == "https" or settings.public_base_url.startswith("https://"):
        response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    if not request.url.path.startswith("/static/"):
        response.headers.setdefault("Cache-Control", "no-store")
    return response


login_attempts: dict[str, deque[float]] = defaultdict(deque)


def _login_allowed(key: str, *, failed: bool = False) -> bool:
    now = time.monotonic()
    attempts = login_attempts[key]
    while attempts and attempts[0] < now - 900:
        attempts.popleft()
    if failed:
        attempts.append(now)
    return len(attempts) < 8


def _principal(token: str | None) -> Principal | None:
    return runtime.auth.principal(token)


def _require_api(token: str | None, *, manage: bool = False, admin: bool = False) -> Principal:
    principal = _principal(token)
    if not principal:
        raise HTTPException(401, "Authentication required")
    if admin and not principal.is_admin:
        raise HTTPException(403, "Administrator access required")
    if manage and not principal.can_manage:
        raise HTTPException(403, "Manager access required")
    return principal


def _csrf(principal: Principal, value: str | None) -> None:
    try:
        runtime.auth.require_csrf(principal, value)
    except ValueError as exc:
        raise HTTPException(403, str(exc)) from exc


def _context(request: Request, principal: Principal, section: str, **values: Any) -> dict[str, Any]:
    unread = runtime.database.unread_notification_count(principal.user_id) if principal.user_id else 0
    return {
        "request": request,
        "principal": principal,
        "section": section,
        "csrf_token": principal.csrf_token,
        "unread_notifications": unread,
        "public_base_url": settings.public_base_url,
        "business_suite_public_url": settings.business_suite_public_url,
        **values,
    }


def _redirect(path: str, message: str = "", error: str = "") -> RedirectResponse:
    values = {key: value for key, value in (("message", message), ("error", error)) if value}
    target = path + (("?" if "?" not in path else "&") + urlencode(values) if values else "")
    return RedirectResponse(target, status_code=303)


def _audit(principal: Principal, action: str, entity_type: str, entity_id: str = "", detail: dict[str, Any] | None = None) -> None:
    runtime.database.audit(principal.user_id, principal.username, action, entity_type, entity_id, detail)


def _preferences(
    new_calls: str | None,
    completed: str | None,
    emergencies: str | None,
    email_notifications: str | None,
) -> dict[str, bool]:
    return {
        "notify_new_calls": new_calls is not None,
        "notify_completed_calls": completed is not None,
        "notify_emergencies": emergencies is not None,
        "email_notifications": email_notifications is not None,
    }


def _session_cookie(response: RedirectResponse, token: str) -> None:
    response.set_cookie(
        "floodman_session",
        token,
        httponly=True,
        secure=settings.public_base_url.startswith("https://"),
        samesite="strict",
        max_age=settings.session_hours * 3600,
        path="/",
    )


def _voice_catalog(voices: list[str]) -> list[dict[str, str]]:
    output = []
    for voice in voices:
        parts = voice.split("_", 1)
        output.append(
            {
                "id": voice,
                "name": parts[1].replace("_", " ").title() if len(parts) == 2 else voice,
                "accent": "English" if voice.startswith("pocket_") else ("British English" if voice.startswith("b") else "American English"),
                "gender": "Preset voice" if voice.startswith("pocket_") else ("Female" if len(voice) > 1 and voice[1] == "f" else "Male"),
            }
        )
    return output


def _wav_response(pcm: bytes) -> Response:
    output = io.BytesIO()
    with wave.open(output, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(8000)
        wav.writeframes(pcm)
    return Response(
        output.getvalue(),
        media_type="audio/wav",
        headers={"Cache-Control": "no-store", "Content-Disposition": 'inline; filename="voice-preview.wav"'},
    )


@app.get("/health")
async def health() -> dict[str, Any]:
    return {"ok": True, "service": "floodman-voice-appliance"}


@app.get("/ready")
async def ready() -> JSONResponse:
    llm = await runtime.llm.health() if runtime.ready else False
    deterministic_fallback = settings.voice_llm_provider in {"xai", "grok_account"}
    stt_ready = getattr(runtime.stt, "ready", getattr(runtime.stt, "_model", None) is not None)
    tts_ready = getattr(runtime.tts, "ready", getattr(runtime.tts, "_kokoro", None) is not None)
    value = {
        "ready": bool(runtime.ready and (llm or deterministic_fallback) and stt_ready and tts_ready),
        "llm": llm,
        "llm_degraded": bool(runtime.ready and deterministic_fallback and
                             not getattr(runtime.llm, "remote_healthy", llm)),
        "stt": stt_ready,
        "tts": tts_ready,
        "voice_engine": settings.voice_engine,
        "local_voice_stack": settings.local_voice_stack,
        "primary_model_profile": settings.voice_llm_provider if deterministic_fallback else settings.primary_model_profile,
        "primary_model": getattr(runtime.llm, "model_name", settings.llama_model_alias),
        "local_llm_enabled": settings.local_llm_enabled,
        "local_ai_device": settings.local_ai_device,
        "local_ai_only": settings.local_ai_only,
        "llm_provider": getattr(runtime.llm, "provider_name", "local-llama"),
        "stt_provider": getattr(runtime.stt, "provider_name", "local-whisper"),
        "tts_provider": getattr(runtime.tts, "provider_name", "local-kokoro"),
        "conversation_runtime": (
            "tel-agent-full-duplex" if settings.voice_engine == "tel_agent" else "floodman-local"
        ),
        "streaming_stt": bool(getattr(runtime.stt, "streaming", False)),
        "streaming_llm": settings.voice_engine == "tel_agent",
        "streaming_tts": bool(getattr(runtime.tts, "streaming", False)),
        "conversation_features": [
            "continuous-transcription" if getattr(runtime.stt, "streaming", False) else "local-utterance-transcription",
            "streamed-token-to-phrase-replies",
            "barge-in",
            "spoken-only-transcript",
            "caller-id",
            "deterministic-transfer",
            "local-first-intake",
            "knowledge",
            "team-notifications",
            "business-suite-sync",
        ] if settings.voice_engine == "tel_agent" else [],
        "email": runtime.notifier.email.configuration.configured,
        "sms": settings.twilio_sms_configured,
    }
    return JSONResponse(value, status_code=200 if value["ready"] else 503)


@app.get("/service-worker.js", include_in_schema=False)
async def service_worker() -> FileResponse:
    return FileResponse(
        PROJECT_ROOT / "static" / "service-worker.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.get("/sms-program", response_class=HTMLResponse)
async def sms_program(request: Request):
    return templates.TemplateResponse(
        request,
        "legal.html",
        {
            "page_title": "SMS program",
            "page_eyebrow": "Floodman Call Center operational alerts",
            "heading": "Floodman Call Center SMS alerts",
            "intro": "Optional text alerts help signed-in Floodman team members respond to customer calls.",
            "sections": (
                (
                    "How enrollment works",
                    "A team member signs in, opens Your profile, enters their own mobile number, and checks the previously unchecked SMS consent box. Administrators cannot enroll another user. We record the number, time, source, and disclosure version as proof of consent. Because the enrollment control is protected by sign-in, this public page reproduces the exact disclosure shown beside that checkbox for compliance review.",
                ),
                (
                    "Consent shown before enrollment",
                    SMS_DISCLOSURE,
                ),
                (
                    "What we send",
                    "Recurring operational alerts about inbound customer calls, completed intakes, and emergency service requests. Messages link to the secure Floodman workspace; message frequency varies with call volume.",
                ),
                (
                    "Cost and cancellation",
                    "Message and data rates may apply. Reply STOP to opt out or turn off SMS alerts in Your profile. Reply HELP for help. Consent is not a condition of employment or purchase.",
                ),
                (
                    "Support",
                    "For program help, email it@floodman.com. Wireless carriers are not liable for delayed or undelivered messages.",
                ),
            ),
        },
    )


@app.get("/privacy", response_class=HTMLResponse)
async def privacy_policy(request: Request):
    return templates.TemplateResponse(
        request,
        "legal.html",
        {
            "page_title": "Privacy policy",
            "page_eyebrow": "Floodman Call Center SMS privacy",
            "heading": "SMS privacy policy",
            "intro": "This policy explains how Floodman handles mobile information for its operational alert program.",
            "sections": (
                (
                    "Information we collect",
                    "We collect a participating team member's mobile number, notification choices, consent timestamp and version, and delivery records so we can provide and audit requested operational alerts.",
                ),
                (
                    "Message frequency and charges",
                    "Message frequency varies with inbound call volume and the alert categories selected by the user. Message and data rates may apply.",
                ),
                (
                    "How we use mobile information and messaging consent",
                    "We use mobile information only to operate, secure, support, and document the Floodman alert program. We do not share, sell, rent, or provide mobile phone numbers, mobile information, text messaging originator opt-in data, or messaging consent data to third parties or affiliates for marketing or promotional purposes. This restriction applies to every data category described above. We may provide limited data to service providers such as our messaging carrier only as needed to deliver and support the requested program, or when legally required.",
                ),
                (
                    "Choice and retention",
                    "You may opt out at any time by replying STOP or disabling SMS in Your profile. We retain consent and opt-out records as needed for compliance, security, dispute handling, and legal obligations.",
                ),
                (
                    "Contact",
                    "Questions or privacy requests can be sent to it@floodman.com.",
                ),
            ),
        },
    )


@app.get("/terms", response_class=HTMLResponse)
async def sms_terms(request: Request):
    return templates.TemplateResponse(
        request,
        "legal.html",
        {
            "page_title": "SMS terms",
            "page_eyebrow": "Floodman Call Center program terms",
            "heading": "SMS terms and conditions",
            "intro": "These terms apply to optional recurring Floodman Call Center operational text alerts.",
            "sections": (
                (
                    "Program and frequency",
                    "Messages notify enrolled Floodman team members about inbound calls, completed intakes, and emergency service requests. Frequency varies with call volume.",
                ),
                (
                    "Charges and delivery",
                    "Message and data rates may apply. Your carrier may impose additional terms. Carriers are not responsible for delayed or undelivered messages.",
                ),
                (
                    "Opt out and help",
                    "Reply STOP to cancel. You may also disable SMS in Your profile. Reply HELP for help or email it@floodman.com. After an opt-out request, you may receive one confirmation message.",
                ),
                (
                    "Consent and privacy",
                    "Consent is not a condition of employment or purchase. Participation is optional. Mobile information is handled under our Privacy Policy.",
                ),
            ),
        },
    )


# Authentication ------------------------------------------------------
@app.get("/login", response_class=HTMLResponse)
async def login_page(request: Request, floodman_session: str | None = Cookie(default=None)):
    if _principal(floodman_session):
        return RedirectResponse("/", status_code=303)
    return templates.TemplateResponse(
        request,
        "login.html",
        {"user_count": runtime.database.user_count(), "error": request.query_params.get("error", ""), "message": request.query_params.get("message", "")},
    )


@app.post("/login")
async def login(
    request: Request,
    username: str = Form(default=""),
    password: str = Form(default=""),
    recovery_token: str = Form(default=""),
):
    key = f"{request.client.host if request.client else 'unknown'}:{username.strip().lower()}"
    if not _login_allowed(key):
        return _redirect("/login", error="Too many attempts. Wait 15 minutes and try again.")
    session = runtime.auth.authenticate(username, password) if username or password else runtime.auth.authenticate_recovery(recovery_token)
    if not session:
        _login_allowed(key, failed=True)
        return _redirect("/login", error="The username, password, or recovery token was not accepted.")
    login_attempts.pop(key, None)
    token, _ = session
    destination = "/users" if runtime.database.user_count() == 0 else "/"
    response = RedirectResponse(destination, status_code=303)
    _session_cookie(response, token)
    return response


@app.post("/logout")
async def logout(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
):
    principal = _principal(floodman_session)
    if principal:
        _csrf(principal, csrf_token)
    runtime.auth.logout(floodman_session)
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie("floodman_session", path="/")
    return response


# Dashboard and calls -------------------------------------------------
@app.get("/", response_class=HTMLResponse)
async def dashboard(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(
        request,
        "dashboard.html",
        _context(
            request,
            principal,
            "calls",
            calls=runtime.database.list_calls(100),
            counts=runtime.database.dashboard_counts(),
            ready=runtime.ready,
        ),
    )


@app.get("/calls/{call_id}", response_class=HTMLResponse)
async def call_detail(call_id: int, request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    call = runtime.database.get_call(call_id)
    if not call:
        raise HTTPException(404)
    diagnostics = runtime.database.get_call_diagnostics(call_id)
    return templates.TemplateResponse(
        request,
        "call.html",
        _context(request, principal, "calls", call=call, diagnostics=diagnostics,
                 diagnostic_summary=diagnostic_summary(diagnostics), feedback_categories=FEEDBACK_CATEGORIES,
                 briefing=runtime.briefings.view(call),
                 message=request.query_params.get("message", ""), error=request.query_params.get("error", "")),
    )


@app.post("/calls/{call_id}/feedback")
async def call_feedback(
    call_id: int,
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    category: str = Form(default="other"),
    at_seconds: str = Form(default=""),
    note: str = Form(default=""),
):
    principal = _require_api(floodman_session)
    _csrf(principal, csrf_token)
    try:
        if category not in FEEDBACK_CATEGORIES:
            raise ValueError("Select the type of problem.")
        offset = float(at_seconds) if at_seconds.strip() else None
        if offset is not None and (not math.isfinite(offset) or not 0 <= offset <= 86400):
            raise ValueError("Enter seconds from the start of the call, between 0 and 86400.")
        if len(note) > 2000:
            raise ValueError("Keep the description to 2000 characters or fewer.")
        runtime.database.add_call_feedback(call_id, principal.user_id, principal.display_name,
                                           category, offset, note.strip())
    except LookupError:
        raise HTTPException(404, "Call not found")
    except ValueError as exc:
        return _redirect(f"/calls/{call_id}", error=str(exc))
    _audit(principal, "report_problem", "call", str(call_id), {"category": category, "at_seconds": offset})
    return _redirect(f"/calls/{call_id}", message="Problem saved with this call's diagnostics.")


@app.post("/calls/{call_id}/briefing")
async def generate_call_briefing(call_id: int, floodman_session: str | None = Cookie(default=None),
                                csrf_token: str = Form(default="")):
    principal = _require_api(floodman_session, manage=True)
    _csrf(principal, csrf_token)
    if not runtime.briefings.enabled:
        return _redirect(f"/calls/{call_id}", error="Local post-call briefings have not been configured.")
    try:
        runtime.briefings.queue(call_id, force=True)
    except LookupError:
        raise HTTPException(404, "Call not found")
    except ValueError as exc:
        return _redirect(f"/calls/{call_id}", error=str(exc))
    _audit(principal, "queue_briefing", "call", str(call_id))
    return _redirect(f"/calls/{call_id}", message="Briefing queued. It will run while the phone system is idle.")


@app.get("/calls/{call_id}/diagnostics")
async def download_call_diagnostics(call_id: int, floodman_session: str | None = Cookie(default=None)):
    principal = _require_api(floodman_session, manage=True)
    call = runtime.database.get_call(call_id)
    if not call:
        raise HTTPException(404, "Call not found")
    diagnostics = runtime.database.get_call_diagnostics(call_id, limit=5000)
    report = diagnostic_report(call, diagnostics)
    report["collector_status"] = runtime.call_diagnostics.status()
    report["briefing"] = runtime.briefings.view(call)
    _audit(principal, "download_diagnostics", "call", str(call_id))
    return Response(json.dumps(report, ensure_ascii=False, indent=2), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="call-{call_id}-diagnostics.json"'})


@app.post("/calls/{call_id}/edit")
async def edit_call(
    call_id: int,
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    status: str = Form(default="completed"),
    outcome: str = Form(default=""),
    current_stage: str = Form(default=""),
    name: str = Form(default=""),
    email: str = Form(default=""),
    phone: str = Form(default=""),
    address: str = Form(default=""),
    description: str = Form(default=""),
    service_key: str = Form(default=""),
    service_status: str = Form(default=""),
    service_area_status: str = Form(default=""),
    service_area_city: str = Form(default=""),
    property_context: str = Form(default=""),
    timing_summary: str = Form(default=""),
    safety_summary: str = Form(default=""),
    urgency: str = Form(default="normal"),
    department: str = Form(default="estimating"),
    completed: str | None = Form(default=None),
):
    principal = _require_api(floodman_session, manage=True)
    _csrf(principal, csrf_token)
    if status not in {"active", "completed"} or urgency not in {"normal", "emergency"} or department not in {"estimating", "emergency", "billing", "support"}:
        return _redirect(f"/calls/{call_id}", error="One of the selected call values is invalid.")
    values = {key: value for key, value in locals().items() if key in {
        "status", "outcome", "current_stage", "name", "email", "phone", "address", "description", "service_key",
        "service_status", "service_area_status", "service_area_city", "property_context", "timing_summary", "safety_summary", "urgency", "department"
    }}
    values["completed"] = completed is not None
    try:
        runtime.database.update_call(call_id, values)
        _audit(principal, "update", "call", str(call_id), {"fields": sorted(values)})
        return _redirect(f"/calls/{call_id}", message="Call details saved.")
    except (LookupError, ValueError) as exc:
        return _redirect(f"/calls/{call_id}", error=str(exc))


@app.post("/calls/{call_id}/delete")
async def delete_call(
    call_id: int,
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
):
    principal = _require_api(floodman_session, admin=True)
    _csrf(principal, csrf_token)
    if not runtime.database.delete_call(call_id):
        return _redirect("/", error="Call not found.")
    _audit(principal, "delete", "call", str(call_id))
    return _redirect("/", message="Call and its related records were deleted.")


# Users and profile ---------------------------------------------------
@app.get("/users", response_class=HTMLResponse)
async def users_page(request: Request, edit: int | None = None, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    if not principal.is_admin:
        return _redirect("/", error="Administrator access is required.")
    selected = runtime.database.get_user(edit) if edit else None
    return templates.TemplateResponse(
        request,
        "users.html",
        _context(
            request,
            principal,
            "users",
            users=runtime.database.list_users(),
            selected=selected,
            needs_first_admin=runtime.database.user_count() == 0,
            message=request.query_params.get("message", ""),
            error=request.query_params.get("error", ""),
        ),
    )


@app.post("/users/create")
async def create_user(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    username: str = Form(default=""),
    display_name: str = Form(default=""),
    email: str = Form(default=""),
    password: str = Form(default=""),
    role: str = Form(default="viewer"),
    notify_new_calls: str | None = Form(default=None),
    notify_completed_calls: str | None = Form(default=None),
    notify_emergencies: str | None = Form(default=None),
    email_notifications: str | None = Form(default=None),
):
    principal = _require_api(floodman_session, admin=True)
    _csrf(principal, csrf_token)
    try:
        user_id = runtime.auth.create_user(
            username=username,
            display_name=display_name,
            email=email,
            password=password,
            role=role,
            preferences=_preferences(notify_new_calls, notify_completed_calls, notify_emergencies, email_notifications),
            actor=principal,
        )
        _audit(principal, "create", "user", str(user_id), {"username": username.strip().lower(), "role": role})
        return _redirect("/users", message="User account created.")
    except (ValueError, PermissionError, sqlite3.IntegrityError) as exc:
        message = "That username or email address is already in use." if isinstance(exc, sqlite3.IntegrityError) else str(exc)
        return _redirect("/users", error=message)


@app.post("/users/{user_id}/edit")
async def edit_user(
    user_id: int,
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    username: str = Form(default=""),
    display_name: str = Form(default=""),
    email: str = Form(default=""),
    role: str = Form(default="viewer"),
    active: str | None = Form(default=None),
    notify_new_calls: str | None = Form(default=None),
    notify_completed_calls: str | None = Form(default=None),
    notify_emergencies: str | None = Form(default=None),
    email_notifications: str | None = Form(default=None),
):
    principal = _require_api(floodman_session, admin=True)
    _csrf(principal, csrf_token)
    try:
        runtime.auth.update_user(
            user_id,
            username=username,
            display_name=display_name,
            email=email,
            role=role,
            active=active is not None,
            preferences=_preferences(notify_new_calls, notify_completed_calls, notify_emergencies, email_notifications),
            actor=principal,
        )
        _audit(principal, "update", "user", str(user_id), {"username": username.strip().lower(), "role": role, "active": active is not None})
        return _redirect("/users", message="User account updated.")
    except (ValueError, PermissionError, LookupError, sqlite3.IntegrityError) as exc:
        message = "That username or email address is already in use." if isinstance(exc, sqlite3.IntegrityError) else str(exc)
        return _redirect(f"/users?edit={user_id}", error=message)


@app.post("/users/{user_id}/password")
async def change_user_password(
    user_id: int,
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    password: str = Form(default=""),
):
    principal = _require_api(floodman_session)
    _csrf(principal, csrf_token)
    try:
        runtime.auth.set_password(user_id, password, principal)
        _audit(principal, "password_reset", "user", str(user_id))
        if principal.user_id == user_id:
            response = _redirect("/login", message="Password changed. Sign in again.")
            response.delete_cookie("floodman_session", path="/")
            return response
        return _redirect("/users", message="Password changed and the user's sessions were revoked.")
    except (ValueError, PermissionError, LookupError) as exc:
        target = "/profile" if principal.user_id == user_id else f"/users?edit={user_id}"
        return _redirect(target, error=str(exc))


@app.post("/users/{user_id}/delete")
async def delete_user(
    user_id: int,
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
):
    principal = _require_api(floodman_session, admin=True)
    _csrf(principal, csrf_token)
    try:
        runtime.auth.delete_user(user_id, principal)
        _audit(principal, "delete", "user", str(user_id))
        return _redirect("/users", message="User account and its sessions were deleted.")
    except (ValueError, PermissionError, LookupError) as exc:
        return _redirect("/users", error=str(exc))


@app.get("/profile", response_class=HTMLResponse)
async def profile_page(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    if principal.user_id is None:
        return _redirect("/users", error="Create a named user account before configuring a profile.")
    user = runtime.database.get_user(principal.user_id)
    return templates.TemplateResponse(
        request,
        "profile.html",
        _context(
            request,
            principal,
            "profile",
            user=user,
            sms_disclosure=SMS_DISCLOSURE,
            message=request.query_params.get("message", ""),
            error=request.query_params.get("error", ""),
        ),
    )


@app.post("/profile")
async def update_profile(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    display_name: str = Form(default=""),
    email: str = Form(default=""),
    phone: str = Form(default=""),
    notify_new_calls: str | None = Form(default=None),
    notify_completed_calls: str | None = Form(default=None),
    notify_emergencies: str | None = Form(default=None),
    email_notifications: str | None = Form(default=None),
    sms_notifications: str | None = Form(default=None),
):
    principal = _require_api(floodman_session)
    _csrf(principal, csrf_token)
    if principal.user_id is None:
        return _redirect("/users", error="Create a named user account first.")
    user = runtime.database.get_user(principal.user_id)
    if not user:
        return _redirect("/login", error="User account not found.")
    preferences = _preferences(notify_new_calls, notify_completed_calls, notify_emergencies, email_notifications)
    try:
        email = normalize_user_email(email)
        phone = normalize_sms_phone(phone)
        if preferences["email_notifications"] and not email:
            raise ValueError("An email address is required when email alerts are enabled.")
        sms_enabled = sms_notifications is not None
        if sms_enabled and not phone:
            raise ValueError("A mobile number is required when SMS alerts are enabled.")
        runtime.database.update_user(
            principal.user_id,
            user["username"],
            str(display_name or "").strip()[:80] or user["display_name"],
            user["role"],
            bool(user["active"]),
            preferences,
            email,
        )
        runtime.database.update_sms_consent(
            principal.user_id,
            phone,
            sms_enabled,
            source="authenticated_profile",
            disclosure_version=SMS_DISCLOSURE_VERSION,
            disclosure_text=SMS_DISCLOSURE,
        )
    except (ValueError, sqlite3.IntegrityError) as exc:
        message = "That email address is already in use." if isinstance(exc, sqlite3.IntegrityError) else str(exc)
        return _redirect("/profile", error=message)
    _audit(principal, "update", "profile", str(principal.user_id))
    return _redirect("/profile", message="Profile and notification preferences saved.")


# Knowledge and service area -----------------------------------------
@app.get('/learning', response_class=HTMLResponse)
async def learning_page(request: Request, source: str = '', page_number: int = 1,
                        floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal or not principal.can_manage:
        return RedirectResponse('/login', status_code=303)
    if runtime.learning is None:
        raise HTTPException(503, 'Learning storage is unavailable. Live calls remain available.')
    page_number = max(1, min(100000, page_number))
    report = await asyncio.to_thread(runtime.learning.status)
    rows = await asyncio.to_thread(runtime.learning.store.listing, 50, (page_number-1)*50)
    selected = await asyncio.to_thread(runtime.learning.store.source, source) if re.fullmatch('[a-f0-9]{64}', source) else None
    return templates.TemplateResponse(request, 'learning.html', _context(request, principal, 'learning',
        report=report, rows=rows, selected=selected, page_number=page_number))


@app.get('/api/learning')
async def learning_status(floodman_session: str | None = Cookie(default=None)):
    _require_api(floodman_session, manage=True)
    if runtime.learning is None: raise HTTPException(503, 'Learning storage is unavailable.')
    return await asyncio.to_thread(runtime.learning.status)


@app.post('/learning/control')
async def learning_control(action: str = Form(default=''), csrf_token: str = Form(default=''),
                           floodman_session: str | None = Cookie(default=None)):
    principal = _require_api(floodman_session, manage=True)
    _csrf(principal, csrf_token)
    if runtime.learning is None: raise HTTPException(503, 'Learning storage is unavailable.')
    try:
        await asyncio.to_thread(runtime.learning.control, action)
        _audit(principal, action, 'learning', detail={'provider_writes': 0})
        return _redirect('/learning', message='Learning control saved.')
    except (ValueError, SourceError):
        return _redirect('/learning', error='The learning connection or action needs review.')


@app.post('/learning/review')
async def learning_review(source: str = Form(default=''), fingerprint: str = Form(default=''),
                          action: str = Form(default=''), question: str = Form(default=''),
                          answer: str = Form(default=''), confirmed: str = Form(default=''),
                          csrf_token: str = Form(default=''), floodman_session: str | None = Cookie(default=None)):
    principal = _require_api(floodman_session, manage=True)
    _csrf(principal, csrf_token)
    if runtime.learning is None: raise HTTPException(503, 'Learning storage is unavailable.')
    try:
        if not re.fullmatch('[a-f0-9]{64}', source): raise ValueError('Choose a source conversation.')
        if action == 'approve':
            slug = await asyncio.to_thread(runtime.learning.publish, source, fingerprint, runtime.knowledge, question, answer, confirmed == 'yes')
            _audit(principal, 'approve', 'learning', source, {'knowledge_slug': slug})
            message = 'Reviewed answer published to Avery’s local knowledge.'
        elif action == 'reject':
            await asyncio.to_thread(runtime.learning.store.review, source, fingerprint, 'rejected')
            _audit(principal, 'reject', 'learning', source)
            message = 'Draft rejected. Avery was not changed.'
        elif action == 'retry':
            await asyncio.to_thread(runtime.learning.store.retry, source)
            _audit(principal, 'retry', 'learning', source)
            message = 'Local analysis queued again.'
        else: raise ValueError('Choose an available review action.')
        return _redirect('/learning?source='+source, message=message)
    except ValueError as exc:
        return _redirect('/learning?source='+source, error=str(exc))


@app.get("/knowledge", response_class=HTMLResponse)
async def knowledge_page(request: Request, edit: str = "", floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    selected = runtime.knowledge.managed_document(edit) if edit else None
    return templates.TemplateResponse(
        request,
        "knowledge.html",
        _context(
            request,
            principal,
            "knowledge",
            documents=runtime.knowledge.managed_documents(),
            selected=selected,
            message=request.query_params.get("message", ""),
            error=request.query_params.get("error", ""),
        ),
    )


@app.post("/knowledge/save")
async def save_knowledge(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    slug: str = Form(default=""),
    original_slug: str = Form(default=""),
    title: str = Form(default=""),
    category: str = Form(default="general"),
    tags: str = Form(default=""),
    body: str = Form(default=""),
    approved: str | None = Form(default=None),
):
    principal = _require_api(floodman_session, manage=True)
    _csrf(principal, csrf_token)
    try:
        saved = runtime.knowledge.save_document(
            slug=slug,
            original_slug=original_slug,
            title=title,
            category=category,
            tags=tags,
            body=body,
            approved=approved is not None,
        )
        _audit(principal, "save", "knowledge", saved, {"approved": approved is not None})
        return _redirect(f"/knowledge?edit={saved}", message="Knowledge document saved and reloaded.")
    except (ValueError, LookupError) as exc:
        return _redirect("/knowledge", error=str(exc))


@app.post("/knowledge/{slug}/delete")
async def delete_knowledge(
    slug: str,
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
):
    principal = _require_api(floodman_session, admin=True)
    _csrf(principal, csrf_token)
    try:
        runtime.knowledge.delete_document(slug)
        _audit(principal, "delete", "knowledge", slug)
        return _redirect("/knowledge", message="Knowledge document deleted.")
    except (ValueError, LookupError) as exc:
        return _redirect("/knowledge", error=str(exc))


@app.get("/service-area", response_class=HTMLResponse)
async def service_area_page(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(
        request,
        "service_area.html",
        _context(
            request,
            principal,
            "service-area",
            service_area=runtime.business.configuration(),
            message=request.query_params.get("message", ""),
            error=request.query_params.get("error", ""),
        ),
    )


@app.post("/service-area")
async def save_service_area(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    state: str = Form(default=""),
    description: str = Form(default=""),
    cities: str = Form(default=""),
):
    principal = _require_api(floodman_session, manage=True)
    _csrf(principal, csrf_token)
    try:
        values = [value for value in re.split(r"[\r\n,]+", cities) if value.strip()]
        runtime.business.save_configuration(state, description, values)
        _audit(principal, "save", "service_area", state, {"city_count": len(values)})
        return _redirect("/service-area", message="Service area saved and reloaded.")
    except ValueError as exc:
        return _redirect("/service-area", error=str(exc))


# Notification center and browser push -------------------------------
@app.get("/notifications", response_class=HTMLResponse)
async def notifications_page(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    if principal.user_id is None:
        return _redirect("/users", error="Create a named user account to receive notifications.")
    subscriptions = [
        {key: row[key] for key in ("id", "user_agent", "created_at", "last_success_at", "failure_count")}
        for row in runtime.database.list_push_subscriptions(principal.user_id)
    ]
    return templates.TemplateResponse(
        request,
        "notifications.html",
        _context(
            request,
            principal,
            "notifications",
            notifications=runtime.database.list_user_notifications(principal.user_id),
            subscriptions=subscriptions,
            push_available=bool(runtime.notifier.web_push.public_key),
            push_secure=settings.public_base_url.startswith("https://"),
            user=runtime.database.get_user(principal.user_id),
            email_config=runtime.notifier.email.configuration.public_dict(),
            message=request.query_params.get("message", ""),
            error=request.query_params.get("error", ""),
        ),
    )


@app.post("/notifications/read-all")
async def read_all_notifications(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
):
    principal = _require_api(floodman_session)
    _csrf(principal, csrf_token)
    if principal.user_id is not None:
        runtime.database.mark_notifications_read(principal.user_id)
    return _redirect("/notifications", message="Notifications marked as read.")


@app.post("/notifications/{notification_id}/delete")
async def delete_notification(
    notification_id: int,
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
):
    principal = _require_api(floodman_session)
    _csrf(principal, csrf_token)
    if principal.user_id is not None:
        runtime.database.delete_user_notification(principal.user_id, notification_id)
    return _redirect("/notifications", message="Notification removed.")


@app.post("/notifications/test")
async def test_notification(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
):
    principal = _require_api(floodman_session)
    _csrf(principal, csrf_token)
    if principal.user_id is None:
        return _redirect("/users", error="Create a named user account first.")
    await runtime.notifier.web_push.publish_manual(
        principal.user_id,
        "Floodman notifications are ready",
        "This device can receive secure call alerts.",
    )
    return _redirect("/notifications", message="Test notification sent.")


@app.post("/notifications/test-email")
async def test_personal_email(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
):
    principal = _require_api(floodman_session)
    _csrf(principal, csrf_token)
    if principal.user_id is None:
        return _redirect("/users", error="Create a named user account first.")
    user = runtime.database.get_user(principal.user_id)
    if not user or not user["email"]:
        return _redirect("/profile", error="Add an email address to your profile first.")
    status, response = await runtime.notifier.email.send(
        user["email"],
        "Floodman email notifications are ready",
        f"Your Floodman account can receive call email alerts.\n\nOpen the secure dashboard:\n{settings.public_base_url}/notifications",
    )
    _audit(principal, "test", "email_delivery", str(principal.user_id), {"status": status})
    if status != "sent":
        return _redirect("/notifications", error=response)
    return _redirect("/notifications", message="Test email accepted by the mail server.")


@app.get("/api/push/config")
async def push_config(floodman_session: str | None = Cookie(default=None)):
    principal = _require_api(floodman_session)
    return {
        "enabled": principal.user_id is not None,
        "public_key": runtime.notifier.web_push.public_key if principal.user_id is not None else "",
        "secure_context": settings.public_base_url.startswith("https://"),
    }


@app.post("/api/push/subscriptions")
async def subscribe_push(
    payload: PushSubscriptionRequest,
    request: Request,
    floodman_session: str | None = Cookie(default=None),
    x_csrf_token: str | None = Header(default=None),
):
    principal = _require_api(floodman_session)
    _csrf(principal, x_csrf_token)
    if principal.user_id is None:
        raise HTTPException(400, "Named user account required")
    parsed = urlparse(payload.endpoint)
    p256dh = str(payload.keys.get("p256dh") or "")
    auth = str(payload.keys.get("auth") or "")
    if parsed.scheme != "https" or not parsed.netloc or not p256dh or not auth or len(p256dh) > 512 or len(auth) > 512:
        raise HTTPException(400, "Invalid browser push subscription")
    runtime.database.upsert_push_subscription(
        principal.user_id,
        payload.endpoint,
        p256dh,
        auth,
        request.headers.get("user-agent", ""),
    )
    _audit(principal, "subscribe", "push_device")
    return {"ok": True}


@app.delete("/api/push/subscriptions")
async def unsubscribe_push(
    payload: dict[str, Any],
    floodman_session: str | None = Cookie(default=None),
    x_csrf_token: str | None = Header(default=None),
):
    principal = _require_api(floodman_session)
    _csrf(principal, x_csrf_token)
    if principal.user_id is not None:
        runtime.database.delete_push_subscription(principal.user_id, endpoint=str(payload.get("endpoint") or ""))
        _audit(principal, "unsubscribe", "push_device")
    return {"ok": True}


@app.get("/api/notifications/unread")
async def unread_notifications(floodman_session: str | None = Cookie(default=None)):
    principal = _require_api(floodman_session)
    return {"count": runtime.database.unread_notification_count(principal.user_id) if principal.user_id else 0}


# Email delivery configuration --------------------------------------
@app.get("/email-settings", response_class=HTMLResponse)
async def email_settings_page(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    if not principal.is_admin:
        return _redirect("/", error="Administrator access is required.")
    return templates.TemplateResponse(
        request,
        "email_settings.html",
        _context(
            request,
            principal,
            "email-settings",
            email_config=runtime.notifier.email.configuration.public_dict(),
            message=request.query_params.get("message", ""),
            error=request.query_params.get("error", ""),
        ),
    )


@app.post("/email-settings")
async def save_email_settings(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    enabled: str | None = Form(default=None),
    host: str = Form(default=""),
    port: int = Form(default=587),
    security: str = Form(default="starttls"),
    username: str = Form(default=""),
    password: str = Form(default=""),
    from_email: str = Form(default=""),
    from_name: str = Form(default="Floodman Call Center"),
    timeout_seconds: float = Form(default=10.0),
):
    principal = _require_api(floodman_session, admin=True)
    _csrf(principal, csrf_token)
    try:
        configuration = runtime.notifier.email.configure(
            {
                "enabled": enabled is not None,
                "host": host,
                "port": port,
                "security": security,
                "username": username,
                "password": password,
                "from_email": from_email,
                "from_name": from_name,
                "timeout_seconds": timeout_seconds,
            }
        )
        _audit(
            principal,
            "update",
            "email_settings",
            detail={
                "enabled": configuration.enabled,
                "host": configuration.host,
                "port": configuration.port,
                "security": configuration.security,
                "from_email": configuration.from_email,
            },
        )
        return _redirect("/email-settings", message="Email delivery settings saved and activated.")
    except ValueError as exc:
        return _redirect("/email-settings", error=str(exc))


@app.post("/email-settings/test")
async def test_email_settings(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    recipient: str = Form(default=""),
):
    principal = _require_api(floodman_session, admin=True)
    _csrf(principal, csrf_token)
    status, response = await runtime.notifier.email.send(
        recipient,
        "Floodman SMTP test",
        f"Email delivery is connected to the Floodman Call Center.\n\nOpen the secure dashboard:\n{settings.public_base_url}",
    )
    _audit(principal, "test", "email_settings", detail={"status": status})
    if status != "sent":
        return _redirect("/email-settings", error=response)
    return _redirect("/email-settings", message="Test email accepted by the mail server.")


# Voice configuration -------------------------------------------------
@app.get("/assistant", response_class=HTMLResponse)
async def assistant_page(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    return templates.TemplateResponse(
        request, "assistant.html", _context(
            request, principal, "assistant", greeting=runtime.core.greeting(),
            additional_question=QUESTIONS["anything_else"],
            transfer_configured=bool(settings.emergency_transfer_number),
            callback_hours=settings.callback_sla_hours,
            approved_documents=len(runtime.knowledge.documents),
            model_name=("Grok account (" + settings.grok_account_model + ")" if settings.voice_llm_provider == "grok_account" else
                        "Grok (" + settings.xai_model + ")" if settings.voice_llm_provider == "xai" else
                        {"deckard": "Deckard", "haiku8b": "Haiku-trained 8B (Llama)"}.get(settings.primary_model_profile, "Custom local model")),
            current_voice=_voice_catalog([getattr(runtime.tts, "current_voice", settings.kokoro_voice)])[0]["name"],
            current_speed=getattr(runtime.tts, "current_speed", settings.kokoro_speed),
        ),
    )


@app.get("/voice", response_class=HTMLResponse)
async def voice_page(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    if not principal.is_admin:
        return _redirect("/", error="Administrator access is required.")
    voices = await runtime.tts.available_voices()
    return templates.TemplateResponse(
        request,
        "voice.html",
        _context(
            request,
            principal,
            "voice",
            voices=_voice_catalog(voices),
            current_voice=getattr(runtime.tts, "current_voice", settings.kokoro_voice),
            current_speed=getattr(runtime.tts, "current_speed", settings.kokoro_speed),
            preview_greeting=runtime.core.greeting(),
            message=request.query_params.get("message", ""),
            error=request.query_params.get("error", ""),
        ),
    )


@app.post("/voice")
async def save_voice(
    floodman_session: str | None = Cookie(default=None),
    csrf_token: str = Form(default=""),
    voice: str = Form(default=""),
    speed: float = Form(default=1.0),
):
    principal = _require_api(floodman_session, admin=True)
    _csrf(principal, csrf_token)
    if runtime.audio.active_calls:
        return _redirect("/voice", error="Wait for the active phone call to finish before changing the voice.")
    try:
        selected_voice, selected_speed = await runtime.tts.configure(voice, speed)
        _audit(principal, "update", "voice", selected_voice, {"speed": selected_speed})
        return _redirect("/voice", message="Voice settings saved. New speech will use this voice immediately.")
    except ValueError as exc:
        return _redirect("/voice", error=str(exc))


@app.post("/api/voice/preview")
async def preview_voice(
    payload: VoicePreviewRequest,
    floodman_session: str | None = Cookie(default=None),
    x_csrf_token: str | None = Header(default=None),
):
    principal = _require_api(floodman_session, admin=True)
    _csrf(principal, x_csrf_token)
    if runtime.audio.active_calls:
        raise HTTPException(409, "A phone call is active. Preview the voice after it finishes.")
    try:
        pcm = await runtime.tts.preview(payload.text, payload.voice, payload.speed)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _wav_response(pcm)


# Diagnostics, audit, and simulator ----------------------------------
@app.get("/call-review", response_class=HTMLResponse)
async def call_review_page(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    if not principal.can_manage:
        return _redirect("/", error="Manager access is required to review call patterns.")
    report = await asyncio.to_thread(quality_report, runtime.database, settings.call_slow_response_ms)
    return templates.TemplateResponse(request, "call_review.html",
                                      _context(request, principal, "call-review", report=report))


@app.get("/api/call-review")
async def call_review_api(floodman_session: str | None = Cookie(default=None)):
    _require_api(floodman_session, manage=True)
    return await asyncio.to_thread(quality_report, runtime.database, settings.call_slow_response_ms)


@app.get("/diagnostics", response_class=HTMLResponse)
async def diagnostics(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    logs: dict[str, str] = {}
    for name in ("appliance.log", "asterisk-full.log", "asterisk-errors.log", "llama.log"):
        path = settings.log_dir / name
        if path.exists():
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()[-160:]
            logs[name] = "\n".join(lines)
    return templates.TemplateResponse(request, "diagnostics.html", _context(request, principal, "diagnostics", logs=logs, ready=runtime.ready))


@app.get("/audit", response_class=HTMLResponse)
async def audit_page(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    if not principal.is_admin:
        return _redirect("/", error="Administrator access is required.")
    return templates.TemplateResponse(request, "audit.html", _context(request, principal, "audit", events=runtime.database.list_audit_events()))


@app.get("/simulator", response_class=HTMLResponse)
async def simulator(request: Request, floodman_session: str | None = Cookie(default=None)):
    principal = _principal(floodman_session)
    if not principal:
        return RedirectResponse("/login", status_code=303)
    if not principal.can_manage:
        return _redirect("/", error="Manager access is required to run simulations.")
    return templates.TemplateResponse(request, "simulator.html", _context(request, principal, "simulator"))


@app.get("/api/calls")
async def api_calls(floodman_session: str | None = Cookie(default=None)):
    _require_api(floodman_session)
    return runtime.database.list_calls(100)


@app.post("/api/simulate")
async def api_simulate(
    payload: SimulatorRequest,
    floodman_session: str | None = Cookie(default=None),
    x_csrf_token: str | None = Header(default=None),
):
    principal = _require_api(floodman_session, manage=True)
    _csrf(principal, x_csrf_token)
    session = runtime.simulators.get(payload.call_uuid) if payload.call_uuid else None
    if payload.call_uuid and session is None:
        raise HTTPException(404, "This test session is unavailable. Start a new test.")
    if payload.reset and session:
        await runtime.simulator_core.disconnect(session, "simulation_reset")
        runtime.simulators.pop(payload.call_uuid, None)
        session = None
    if not session:
        call_uuid = f"sim-{uuid.uuid4()}"
        session = runtime.simulator_core.create_session(call_uuid, "+12315550000", "+12319354921")
        runtime.simulators[call_uuid] = session
        greeting = runtime.simulator_core.greeting()
        runtime.database.add_message(session.call_id, "assistant", greeting)
        return {"call_uuid": call_uuid, "call_id": session.call_id, "reply": greeting, "stage": session.state.stage, "snapshot": session.state.to_dict()}
    call_uuid = session.state.call_uuid
    reply = await runtime.simulator_core.process(session, payload.text)
    if reply.end_call or reply.transfer_number:
        await runtime.simulator_core.disconnect(session, "simulation_completed")
        runtime.simulators.pop(call_uuid, None)
    return {
        "call_uuid": call_uuid,
        "call_id": session.call_id,
        "reply": reply.text,
        "stage": session.state.stage,
        "end_call": reply.end_call,
        "transfer_number": reply.transfer_number,
        "wait_for_caller": reply.wait_for_caller,
        "snapshot": session.state.to_dict(),
    }
