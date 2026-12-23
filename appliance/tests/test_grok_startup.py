from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType

import pytest

from app.config import Settings
from test_cpu_runtime import shell, shell_path


@pytest.fixture
def environment(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ADMIN_TOKEN", "a" * 32)
    monkeypatch.setenv("INTERNAL_TOKEN", "b" * 32)
    monkeypatch.setenv("LOCAL_AI_DEVICE", "cpu")
    monkeypatch.setenv("PRIMARY_MODEL_PROFILE", "deckard")
    monkeypatch.setenv("LOCAL_VOICE_STACK", "standard")
    monkeypatch.setenv("LOCAL_AI_ONLY", "true")
    monkeypatch.setenv("SIP_MODE", "disabled")
    monkeypatch.setenv("POST_CALL_BRIEFINGS_ENABLED", "false")
    monkeypatch.setenv("BRIEFING_BACKEND", "primary")
    for name in (
        "VOICE_LLM_PROVIDER", "XAI_API_KEY", "XAI_MODEL", "XAI_TIMEOUT_SECONDS",
        "XAI_REASONING_EFFORT", "XAI_LOCAL_FALLBACK", "LOCAL_DECKARD_BRIEFINGS",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def select_xai(monkeypatch):
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "xai")
    monkeypatch.setenv("LOCAL_AI_ONLY", "false")
    monkeypatch.setenv("XAI_API_KEY", "test-xai-secret")


def load_script(project_root, name):
    spec = importlib.util.spec_from_file_location(f"grok_{name}", project_root / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_local_default_keeps_primary_model_and_ignores_retained_xai_key(environment, monkeypatch):
    monkeypatch.setenv("XAI_API_KEY", "retained-xai-secret")
    settings = Settings.from_env()
    assert settings.voice_llm_provider == "auto"
    assert settings.local_llm_enabled
    assert settings.local_ai_only
    assert settings.xai_model == "grok-4.3"
    assert settings.xai_reasoning_effort == "none"
    assert "retained-xai-secret" not in repr(settings)


def test_xai_requires_explicit_cloud_opt_in_and_credentials(environment, monkeypatch):
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "xai")
    monkeypatch.setenv("XAI_API_KEY", "test-xai-secret")
    with pytest.raises(ValueError, match="LOCAL_AI_ONLY=false"):
        Settings.from_env()
    monkeypatch.setenv("LOCAL_AI_ONLY", "false")
    monkeypatch.setenv("XAI_API_KEY", " ")
    with pytest.raises(ValueError, match="XAI_API_KEY"):
        Settings.from_env()
    monkeypatch.setenv("XAI_API_KEY", "test-xai-secret")
    settings = Settings.from_env()
    assert not settings.local_llm_enabled
    assert settings.xai_timeout_seconds == 4
    assert not settings.xai_local_fallback


@pytest.mark.parametrize("name,value", [
    ("VOICE_LLM_PROVIDER", "grok"),
    ("XAI_LOCAL_FALLBACK", "maybe"),
    ("XAI_REASONING_EFFORT", "extreme"),
    ("XAI_TIMEOUT_SECONDS", "nan"),
    ("XAI_MODEL", " "),
])
def test_invalid_provider_settings_are_rejected(environment, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError, match=name):
        Settings.from_env()


@pytest.mark.parametrize("value,expected", [("0", 0.2), ("90", 15), ("bad", 4)])
def test_xai_deadline_is_bounded(environment, monkeypatch, value, expected):
    monkeypatch.setenv("XAI_TIMEOUT_SECONDS", value)
    assert Settings.from_env().xai_timeout_seconds == expected


def test_grok_47_rejects_unsupported_none_reasoning(environment, monkeypatch):
    select_xai(monkeypatch)
    monkeypatch.setenv("XAI_MODEL", "grok-4.7")
    with pytest.raises(ValueError, match="XAI_REASONING_EFFORT"):
        Settings.from_env()
    monkeypatch.setenv("XAI_REASONING_EFFORT", "low")
    assert Settings.from_env().xai_reasoning_effort == "low"


def test_local_model_retained_only_for_explicit_fallback_or_primary_briefings(environment, monkeypatch):
    select_xai(monkeypatch)
    settings = Settings.from_env()
    assert not settings.local_llm_enabled
    assert replace(settings, voice_llm_provider="local").local_llm_enabled
    assert replace(settings, xai_local_fallback=True).local_llm_enabled
    assert replace(settings, post_call_briefings_enabled=True).local_llm_enabled
    assert not replace(settings, post_call_briefings_enabled=True, briefing_backend="ollama").local_llm_enabled
    assert not replace(settings, post_call_briefings_enabled=True, briefing_backend="local_api").local_llm_enabled


@pytest.mark.parametrize("local_fallback", [False, True])
def test_xai_downloads_keep_speech_models_and_optional_local_fallback(
    environment, monkeypatch, project_root, local_fallback,
):
    select_xai(monkeypatch)
    monkeypatch.setenv("XAI_LOCAL_FALLBACK", str(local_fallback).lower())
    module = load_script(project_root, "download_models")
    speech, primary = [], []
    fake_huggingface = ModuleType("huggingface_hub")
    fake_huggingface.snapshot_download = lambda **kwargs: speech.append(kwargs)
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_huggingface)
    monkeypatch.setattr(module, "ensure_primary_model", lambda model, data: primary.append((model, data)))
    monkeypatch.setattr(module, "download", lambda url, path: speech.append(path))
    assert module.main() == 0
    assert bool(primary) is local_fallback
    assert speech[0]["repo_id"] == "Systran/faster-whisper-small.en"
    assert len(speech) == 3  # Whisper, Kokoro weights, and Kokoro voices.
    assert all(path.is_relative_to(environment) for path in speech[1:])
    assert speech[0]["local_dir"].is_relative_to(environment)


def test_cloud_preflight_skips_llm_weights_but_requires_speech_assets(environment, monkeypatch, project_root, capsys):
    select_xai(monkeypatch)
    module = load_script(project_root, "preflight")
    settings = Settings.from_env()
    monkeypatch.setattr(sys, "argv", ["preflight.py"])
    assert not settings.llm_model_path.exists()
    assert module.main() == 1
    for path in (settings.kokoro_model_path, settings.kokoro_voices_path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    assert module.main() == 0
    output = capsys.readouterr().out
    assert "llm_model:" not in output
    assert "[FAIL] kokoro_model:" in output
    monkeypatch.setenv("XAI_LOCAL_FALLBACK", "true")
    assert module.main() == 1
    assert "[FAIL] llm_model:" in capsys.readouterr().out


@pytest.mark.parametrize("local_enabled", [False, True])
def test_control_launcher_waits_only_for_enabled_local_model_and_preserves_arguments(
    project_root, tmp_path, local_enabled,
):
    launcher = tmp_path / "start-voice-control.sh"
    launcher.write_text((project_root / "scripts/start-voice-control.sh").read_text(), encoding="utf-8", newline="\n")
    marker = tmp_path / "wait-used"
    wait = tmp_path / "wait-for-ready.sh"
    wait.write_text(
        '#!/usr/bin/env bash\nset -euo pipefail\nprintf ready > "$WAIT_MARKER"\nshift 2\nexec "$@"\n',
        encoding="utf-8", newline="\n",
    )
    wait.chmod(0o755)
    literal = "caller $(echo injected); 'quoted'"
    result = subprocess.run(
        [shell(), str(launcher), shell_path(Path(sys.executable)), "-c", "import sys; print(sys.argv[1])", literal],
        env=dict(os.environ, FLOODMAN_LOCAL_LLM_ENABLED=str(local_enabled).lower(), WAIT_MARKER=shell_path(marker)),
        capture_output=True, text=True, timeout=5,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == literal
    assert marker.exists() is local_enabled


def test_both_container_profiles_derive_local_startup_from_settings(project_root):
    for path in ("scripts/entrypoint.sh", "unified/entrypoint.sh"):
        source = (project_root / path).read_text()
        assert "Settings.from_env().local_llm_enabled" in source
        assert source.index("export FLOODMAN_LOCAL_LLM_ENABLED") < source.index("/scripts/download_models.py")
    for path, section in (
        ("supervisor/supervisord.conf", "[program:llama]"),
        ("unified/voice-supervisor.conf", "[program:voice-llama]"),
    ):
        source = (project_root / path).read_text().split(section, 1)[1].split("[program:", 1)[0]
        assert "autostart=%(ENV_FLOODMAN_LOCAL_LLM_ENABLED)s" in source
    unified = (project_root / "unified/start-voice-control.sh").read_text()
    assert "/scripts/start-voice-control.sh" in unified
    assert "/scripts/wait-for-ready.sh" not in unified
