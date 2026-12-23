from __future__ import annotations

import importlib
import sys

import pytest

from app.config import Settings
from app.grok_account import GrokAccountLLM


@pytest.fixture
def configured(monkeypatch, tmp_path, project_root):
    values = {
        "DATA_DIR": str(tmp_path),
        "CONFIG_DIR": str(project_root / "config"),
        "SERVICE_AREA_PATH": str(project_root / "config/service_area.yaml"),
        "KNOWLEDGE_DIR": str(project_root / "knowledge"),
        "PRIMARY_MODEL_PROFILE": "haiku8b",
        "LOCAL_VOICE_STACK": "streaming_trial",
        "LOCAL_AI_DEVICE": "cpu",
        "VOICE_ENGINE": "tel_agent",
        "LOCAL_AI_ONLY": "false",
        "VOICE_LLM_PROVIDER": "grok_account",
        "GROK_ACCOUNT_LOCAL_FALLBACK": "false",
        "POST_CALL_BRIEFINGS_ENABLED": "false",
        "BRIEFING_BACKEND": "primary",
        "XAI_API_KEY": "retained-unrelated-key",
        "GROQ_API_KEY": "retained-unrelated-key",
        "DEEPGRAM_API_KEY": "retained-unrelated-key",
        "ELEVENLABS_API_KEY": "retained-unrelated-key",
        "ELEVENLABS_VOICE_ID": "retained-unrelated-voice",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    for name in ("MODEL_DIR", "CACHE_DIR", "GROK_ACCOUNT_HOME", "GROK_ACCOUNT_EXECUTABLE"):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def test_account_answering_keeps_the_existing_local_streaming_profile(configured):
    settings = Settings.from_env()
    assert settings.voice_llm_provider == "grok_account"
    assert settings.local_ai_only is False
    assert settings.local_voice_stack == "streaming_trial"
    assert settings.primary_model_profile == "haiku8b"
    assert settings.voice_engine == "tel_agent" and settings.local_ai_device == "cpu"
    assert settings.local_llm_enabled is False


@pytest.mark.parametrize("fallback", [False, True])
def test_streaming_profile_has_an_explicit_local_model_fallback(configured, monkeypatch, fallback):
    monkeypatch.setenv("GROK_ACCOUNT_LOCAL_FALLBACK", str(fallback).lower())
    assert Settings.from_env().local_llm_enabled is fallback


@pytest.mark.parametrize("provider", ["auto", "local", "xai"])
def test_other_cloud_modes_cannot_enable_the_streaming_trial(configured, monkeypatch, provider):
    monkeypatch.setenv("VOICE_LLM_PROVIDER", provider)
    with pytest.raises(ValueError, match="streaming trial"):
        Settings.from_env()


def test_retained_groq_credentials_do_not_allow_cloud_streaming(configured, monkeypatch):
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "auto")
    monkeypatch.setenv("GROQ_API_KEY", "existing-groq-credential")
    with pytest.raises(ValueError, match="streaming trial"):
        Settings.from_env()


def test_existing_fully_local_streaming_mode_stays_valid(configured, monkeypatch):
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "auto")
    monkeypatch.setenv("LOCAL_AI_ONLY", "true")
    settings = Settings.from_env()
    assert settings.local_ai_only and settings.local_voice_stack == "streaming_trial"
    assert settings.local_llm_enabled


@pytest.mark.parametrize("name,value", [("VOICE_ENGINE", "local"), ("LOCAL_AI_DEVICE", "cuda")])
def test_account_mode_preserves_streaming_device_and_engine_guards(configured, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match="streaming trial"):
        Settings.from_env()


def test_account_provider_still_requires_explicit_external_model_opt_in(configured, monkeypatch):
    monkeypatch.setenv("LOCAL_AI_ONLY", "true")
    with pytest.raises(ValueError, match="LOCAL_AI_ONLY=false"):
        Settings.from_env()


def test_account_runtime_preserves_streaming_recognition_and_pocket_voice(configured, monkeypatch):
    import app.pocket_tts as pocket_module
    import app.streaming_stt as streaming_module
    import app.tel_agent_runtime as provider_module

    class StreamingSpeech:
        def __init__(self, settings):
            self.settings = settings

    class PocketVoice:
        def __init__(self, settings):
            self.settings = settings

    def unwanted_cloud_speech(_settings):
        pytest.fail("An account model must not replace the existing local streaming speech stack")

    monkeypatch.setattr(streaming_module, "StreamingLocalSTT", StreamingSpeech)
    monkeypatch.setattr(pocket_module, "PocketTTS", PocketVoice)
    monkeypatch.setattr(provider_module, "TelAgentSTT", unwanted_cloud_speech)
    monkeypatch.setattr(provider_module, "TelAgentTTS", unwanted_cloud_speech)
    previous = sys.modules.pop("app.main", None)
    try:
        module = importlib.import_module("app.main")
        runtime = module.Runtime()
        assert isinstance(runtime.llm, GrokAccountLLM)
        assert isinstance(runtime.stt, StreamingSpeech)
        assert isinstance(runtime.tts, PocketVoice)
        assert runtime.stt.settings.local_voice_stack == "streaming_trial"
        assert runtime.tts.settings.primary_model_profile == "haiku8b"
    finally:
        sys.modules.pop("app.main", None)
        if previous is not None:
            sys.modules["app.main"] = previous
