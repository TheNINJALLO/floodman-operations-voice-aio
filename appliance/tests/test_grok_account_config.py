from __future__ import annotations

import importlib.util
import os
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest

from app.config import Settings


@pytest.fixture
def environment(tmp_path, monkeypatch):
    values = {
        "DATA_DIR": str(tmp_path), "ADMIN_TOKEN": "a" * 32, "INTERNAL_TOKEN": "b" * 32,
        "LOCAL_AI_DEVICE": "cpu", "PRIMARY_MODEL_PROFILE": "deckard", "LOCAL_VOICE_STACK": "standard",
        "VOICE_LLM_PROVIDER": "grok_account", "LOCAL_AI_ONLY": "false", "SIP_MODE": "disabled",
        "POST_CALL_BRIEFINGS_ENABLED": "false", "BRIEFING_BACKEND": "primary",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    for name in (
        "GROK_ACCOUNT_EXECUTABLE", "GROK_ACCOUNT_HOME", "GROK_ACCOUNT_MODEL", "GROK_ACCOUNT_TIMEOUT_SECONDS",
        "GROK_ACCOUNT_LOCAL_FALLBACK", "XAI_API_KEY", "XAI_MODEL", "XAI_REASONING_EFFORT",
        "XAI_TIMEOUT_SECONDS", "XAI_LOCAL_FALLBACK", "LOCAL_DECKARD_BRIEFINGS",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def load_script(project_root, name):
    spec = importlib.util.spec_from_file_location(f"grok_account_{name}", project_root / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_account_provider_requires_cloud_opt_in_without_requiring_an_api_key(environment, monkeypatch):
    monkeypatch.setenv("LOCAL_AI_ONLY", "true")
    with pytest.raises(ValueError, match="LOCAL_AI_ONLY=false"):
        Settings.from_env()
    monkeypatch.setenv("LOCAL_AI_ONLY", "false")
    settings = Settings.from_env()
    assert settings.voice_llm_provider == "grok_account"
    assert settings.xai_api_key == ""
    assert settings.grok_account_model == "grok-4.3"
    assert settings.grok_account_timeout_seconds == 4
    assert not settings.grok_account_local_fallback
    assert not settings.local_llm_enabled


def test_account_defaults_keep_authentication_and_executable_under_data_dir(environment):
    settings = Settings.from_env()
    assert settings.grok_account_home == environment / "grok-account"
    assert settings.grok_account_executable == environment / "tools/grok/bin" / ("grok.exe" if os.name == "nt" else "grok")
    assert not settings.grok_account_home.exists()  # Configuration does not copy browser credentials or sign in.


def test_blank_optional_paths_use_the_persistent_defaults(environment, monkeypatch):
    monkeypatch.setenv("GROK_ACCOUNT_EXECUTABLE", " ")
    monkeypatch.setenv("GROK_ACCOUNT_HOME", " ")
    settings = Settings.from_env()
    assert settings.grok_account_home == environment / "grok-account"
    assert settings.grok_account_executable.parent == environment / "tools/grok/bin"


def test_account_home_can_be_selected_only_within_data_dir(environment, monkeypatch):
    selected = environment / "accounts/avery"
    monkeypatch.setenv("GROK_ACCOUNT_HOME", str(selected))
    assert Settings.from_env().grok_account_home == selected
    monkeypatch.setenv("GROK_ACCOUNT_HOME", str(environment / "../browser-profile"))
    with pytest.raises(ValueError, match="GROK_ACCOUNT_HOME.*DATA_DIR"):
        Settings.from_env()


def test_account_home_symlink_cannot_escape_data_dir(environment, monkeypatch, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside-account-home")
    linked = environment / "linked-home"
    try:
        linked.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Directory symlinks are unavailable")
    monkeypatch.setenv("GROK_ACCOUNT_HOME", str(linked))
    with pytest.raises(ValueError, match="GROK_ACCOUNT_HOME.*DATA_DIR"):
        Settings.from_env()


@pytest.mark.parametrize("name,value", [
    ("GROK_ACCOUNT_MODEL", " "), ("GROK_ACCOUNT_MODEL", "grok\nmodel"),
    ("GROK_ACCOUNT_TIMEOUT_SECONDS", "nan"), ("GROK_ACCOUNT_TIMEOUT_SECONDS", "inf"),
    ("GROK_ACCOUNT_LOCAL_FALLBACK", "perhaps"),
])
def test_invalid_account_settings_are_rejected(environment, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        Settings.from_env()


@pytest.mark.parametrize("value,expected", [("0", 0.2), ("999", 15), ("invalid", 4)])
def test_account_request_budget_is_bounded(environment, monkeypatch, value, expected):
    monkeypatch.setenv("GROK_ACCOUNT_TIMEOUT_SECONDS", value)
    assert Settings.from_env().grok_account_timeout_seconds == expected


def test_account_mode_keeps_primary_local_model_only_when_required(environment):
    settings = Settings.from_env()
    assert not settings.local_llm_enabled
    assert replace(settings, grok_account_local_fallback=True).local_llm_enabled
    assert replace(settings, post_call_briefings_enabled=True).local_llm_enabled
    assert not replace(settings, post_call_briefings_enabled=True, briefing_backend="ollama").local_llm_enabled
    assert not replace(settings, post_call_briefings_enabled=True, briefing_backend="local_api").local_llm_enabled
    assert replace(settings, voice_llm_provider="auto").local_llm_enabled
    assert replace(settings, voice_llm_provider="local").local_llm_enabled
    assert not replace(settings, voice_llm_provider="xai").local_llm_enabled


@pytest.mark.parametrize("fallback", [False, True])
def test_account_mode_skips_local_llm_download_but_keeps_speech_models(
    environment, monkeypatch, project_root, fallback,
):
    monkeypatch.setenv("GROK_ACCOUNT_LOCAL_FALLBACK", str(fallback).lower())
    module = load_script(project_root, "download_models")
    primary, speech = [], []
    fake_huggingface = ModuleType("huggingface_hub")
    fake_huggingface.snapshot_download = lambda **kwargs: speech.append(kwargs)
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_huggingface)
    monkeypatch.setattr(module, "ensure_primary_model", lambda model, data: primary.append((model, data)))
    monkeypatch.setattr(module, "download", lambda url, path: speech.append(path))
    assert module.main() == 0
    assert bool(primary) is fallback
    assert len(speech) == 3
    assert speech[0]["repo_id"] == "Systran/faster-whisper-small.en"
    assert speech[0]["local_dir"].is_relative_to(environment)
    assert all(path.is_relative_to(environment) for path in speech[1:])


def test_preflight_allows_account_setup_and_approved_replies_before_install_or_login(
    environment, monkeypatch, project_root, capsys,
):
    settings = Settings.from_env()
    for path in (settings.kokoro_model_path, settings.kokoro_voices_path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    module = load_script(project_root, "preflight")
    monkeypatch.setattr(sys, "argv", ["preflight.py"])
    assert not settings.grok_account_executable.exists()
    assert module.main() == 0
    output = capsys.readouterr().out
    assert "[WARN] grok_account_executable:" in output
    assert "[FAIL] llm_model:" not in output
    assert not settings.grok_account_home.exists()

    settings.grok_account_executable.parent.mkdir(parents=True)
    settings.grok_account_executable.touch()
    settings.grok_account_executable.chmod(0o755)
    assert module.main() == 0
    assert "[PASS] grok_account_executable:" in capsys.readouterr().out
    assert not settings.grok_account_home.exists()


def test_default_local_profile_is_unchanged_by_unused_account_configuration(environment, monkeypatch):
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "auto")
    monkeypatch.setenv("LOCAL_AI_ONLY", "true")
    settings = Settings.from_env()
    assert settings.voice_llm_provider == "auto"
    assert settings.local_llm_enabled
    assert settings.primary_model_profile == "deckard"
