from __future__ import annotations

import asyncio
import hashlib
import io
import importlib.util
import os
import re
import shlex
import subprocess
import sys
import zipfile
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml

from test_grok_account import FakeProcess, assert_reaped


BASE_REVISION = "3be358a989cc4a665a2e56d4e9f7cb4672b8da21"
BASE_IMAGE = "ghcr.io/theninjallo/floodman-operations-voice-aio@sha256:912f6ba69f051329fa474189f6fd258bbedcb7a7cb9587115462df382d44faf1"


def test_overlay_rejects_an_unexpected_base_before_copying(project_root):
    dockerfile = (project_root / "Dockerfile.grok-account").read_text(encoding="utf-8")
    assert f"FROM {BASE_IMAGE}\n" in dockerfile
    guard = re.search(r"BASE_SHA256'\n(.*?)\nBASE_SHA256\nVERIFY_BASE", dockerfile, re.S)
    assert guard is not None
    assert dockerfile.index("sha256sum -c") < guard.end() < dockerfile.index("COPY ")
    checks = {}
    for line in guard.group(1).splitlines():
        expected, absolute = line.split("  ", 1)
        assert len(expected) == 64
        relative = absolute.removeprefix("/opt/floodman/")
        assert relative != absolute
        original = subprocess.check_output(
            ["git", "show", f"{BASE_REVISION}:appliance/{relative}"], cwd=project_root.parent,
        )
        assert hashlib.sha256(original).hexdigest() == expected
        checks[relative] = expected
    assert {"app/config.py", "app/main.py", "app/voice_core.py", "app/streaming_stt.py", "app/pocket_tts.py",
            "scripts/entrypoint.sh", "supervisor/supervisord.conf"}.issubset(checks)


def test_overlay_copies_only_the_reviewed_runtime_payload(project_root):
    dockerfile = (project_root / "Dockerfile.grok-account").read_text(encoding="utf-8")
    copies = [shlex.split(line)[1:] for line in dockerfile.splitlines() if line.startswith("COPY ")]
    sources = {source for row in copies for source in row[:-1]}
    assert sources == {
        "app/audiosocket.py", "app/config.py", "app/learning.py", "app/main.py", "app/tel_agent_runtime.py",
        "app/voice_core.py", "app/grok.py", "app/grok_account.py", "app/grok_account_setup.py",
        "app/business.py", "app/call_style.py", "app/company_conversation.py", "app/conversation.py",
        "app/intake.py", "app/intake_flow.py", "app/tel_agent_phone.py", "app/guided_intake.py",
        "app/knowledge.py", "app/llm.py", "app/prepared_answers.py", "app/streaming_stt.py",
        "knowledge/02-common-service-questions.md",
        "scripts/download_models.py", "scripts/entrypoint.sh", "scripts/preflight.py", "scripts/grok_account.py",
        "scripts/start-voice-control.sh", "scripts/smoke_grok_account_image.py",
        "supervisor/supervisord.conf", "templates/learning.html",
    }
    assert all((project_root / source).is_file() for source in sources)
    assert "USER container\nWORKDIR /home/container" in dockerfile
    assert "ENV FLOODMAN_GUIDED_INTAKE=true" in dockerfile
    assert not re.search(r"^(?:ENTRYPOINT|CMD|EXPOSE|HEALTHCHECK)\s", dockerfile, re.M)
    assert not re.search(r"apt-get|pip install|cmake|huggingface|curl |wget ", dockerfile)


def test_every_changed_application_module_is_in_the_image(project_root):
    # Compare the checkout (including new modules) to the immutable base, not
    # just to a second hand-maintained list of COPY instructions.
    dockerfile = (project_root / "Dockerfile.grok-account").read_text(encoding="utf8")
    copied = {path for line in dockerfile.splitlines() if line.startswith("COPY ") and line.endswith(" ./app/")
              for path in shlex.split(line)[1:-1]}
    before = subprocess.check_output(["git", "archive", "--format=zip", BASE_REVISION, "appliance/app"],
                                     cwd=project_root.parent)
    with zipfile.ZipFile(io.BytesIO(before)) as archive:
        files = set(archive.namelist())
        for path in (project_root / "app").rglob("*.py"):
            relative = path.relative_to(project_root).as_posix()
            original = "appliance/" + relative
            if original not in files or path.read_bytes().replace(b"\r\n", b"\n") != archive.read(original).replace(b"\r\n", b"\n"):
                assert relative in copied, f"Missing changed application module in Dockerfile.grok-account: {relative}"


def test_candidate_workflow_cannot_overwrite_a_production_tag(project_root):
    workflow = yaml.safe_load((project_root.parent / ".github/workflows/build-grok-account.yml").read_text())
    assert set(workflow["on"]) == {"push", "workflow_dispatch"}
    assert workflow["on"]["push"]["branches"] == ["codex/grok-account-pterodactyl-6af723cc"]
    assert "tags" not in workflow["on"]["push"]
    assert workflow["jobs"]["build"]["needs"] == "test"
    test_steps = workflow["jobs"]["test"]["steps"]
    assert any("python -m pytest -q" in step.get("run", "") for step in test_steps)
    checkout = next(step for step in test_steps if step.get("uses") == "actions/checkout@v4")
    assert checkout["with"]["fetch-depth"] == 0
    build_steps = workflow["jobs"]["build"]["steps"]
    publish = next(step for step in build_steps if step.get("uses") == "docker/build-push-action@v6")
    assert publish["with"]["file"] == "./appliance/Dockerfile.grok-account"
    assert publish["with"]["tags"] == "${{ env.IMAGE }}:grok-account-${{ github.sha }}"
    smoke = next(step["run"] for step in build_steps if "smoke_grok_account_image.py" in step.get("run", ""))
    assert "--network none" in smoke and "--read-only" in smoke
    assert "--tmpfs /home/container/data:rw,uid=988,gid=988" in smoke
    assert "--entrypoint /opt/venv/bin/python" in smoke
    installer = next(step["run"] for step in build_steps if "/scripts/grok_account.py install" in step.get("run", ""))
    assert "--read-only" in installer and "--network none" not in installer
    assert "source=$NATIVE_AGENT_DATA_DIR,target=/home/container/data" in installer
    assert "install -d -m 0700" in installer and "chown 988:988" in installer
    native = next(step["run"] for step in build_steps if "--initialize-agent" in step.get("run", ""))
    assert "--network none" in native and "--read-only" in native
    assert "--tmpfs /home/container/data:rw,uid=988,gid=988" in native
    assert "source=$NATIVE_AGENT_DATA_DIR/tools/grok/bin/grok,target=/home/container/grok-native,readonly" in native
    assert "GROK_ACCOUNT_EXECUTABLE=/home/container/grok-native" in native
    assert "grok_account.py login" not in installer + native
    assert "grok_account.py probe" not in installer + native


def test_image_smoke_never_starts_models_login_or_network(project_root, tmp_path, monkeypatch, capsys):
    # The production smoke owns its process environment. Keep its direct
    # os.environ.update calls inside a separate mapping for this shared runner.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FASTER_WHISPER_MODEL", "small.en")
    for name in ("MODEL_DIR", "CACHE_DIR", "RUNTIME_DIR", "GROK_ACCOUNT_HOME", "GROK_ACCOUNT_EXECUTABLE"):
        monkeypatch.delenv(name, raising=False)
    forbidden = AsyncMock(side_effect=AssertionError("Image smoke must not start a child process"))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", forbidden)

    def no_http(*_args, **_kwargs):
        raise AssertionError("Image smoke must not open an HTTP client")

    monkeypatch.setattr(httpx, "Client", no_http)
    monkeypatch.setattr(httpx, "AsyncClient", no_http)
    previous = sys.modules.pop("app.main", None)
    try:
        spec = importlib.util.spec_from_file_location("offline_grok_image_smoke", project_root / "scripts/smoke_grok_account_image.py")
        smoke = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(smoke)
        assert smoke.main() == 0
        assert "streaming speech retained" in capsys.readouterr().out
        forbidden.assert_not_called()
    finally:
        sys.modules.pop("app.main", None)
        if previous is not None:
            sys.modules["app.main"] = previous


@pytest.fixture
def native_smoke(project_root, tmp_path, monkeypatch):
    from app.config import Settings

    for key, value in {
        "DATA_DIR": str(tmp_path), "LOCAL_VOICE_STACK": "standard", "PRIMARY_MODEL_PROFILE": "deckard",
        "LOCAL_AI_ONLY": "true", "VOICE_LLM_PROVIDER": "auto", "VOICE_ENGINE": "tel_agent", "LOCAL_AI_DEVICE": "cpu",
        "GROK_ACCOUNT_HOME": str(tmp_path / "grok-account"), "GROK_ACCOUNT_EXECUTABLE": str(tmp_path / "grok-native"),
    }.items():
        monkeypatch.setenv(key, value)
    spec = importlib.util.spec_from_file_location("offline_grok_native_initialize", project_root / "scripts/smoke_grok_account_image.py")
    smoke = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(smoke)
    return smoke, Settings.from_env()


@pytest.mark.asyncio
async def test_native_smoke_uses_exact_provider_command_and_sends_only_initialize(native_smoke, monkeypatch):
    from app.grok_account import account_agent_command

    smoke, settings = native_smoke

    def initialize(process, request):
        assert request["method"] == "initialize", "No authentication, sessions, or model requests are allowed"
        assert request["params"] == {"protocolVersion": 1, "clientCapabilities": {}}
        process.result(request, {"protocolVersion": 1, "authMethods": [{"id": "grok.com"}]})
        return True

    process = FakeProcess(initialize)
    spawn = AsyncMock(return_value=process)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    await smoke.initialize_native_agent(settings)
    assert spawn.call_args.args == account_agent_command(settings)
    assert spawn.call_args.kwargs["stderr"] == asyncio.subprocess.DEVNULL
    assert spawn.call_args.kwargs["env"]["GROK_HOME"] == str(settings.grok_account_home)
    assert len(process.received) == 1
    assert_reaped(process)


@pytest.mark.asyncio
@pytest.mark.parametrize("methods", [[{"id": "cached_token"}, {"id": "grok.com"}], [{"id": "xai.api_key"}], []])
async def test_native_smoke_rejects_unexpected_auth_state_without_authenticating(native_smoke, monkeypatch, methods):
    smoke, settings = native_smoke

    def initialize(process, request):
        assert request["method"] == "initialize"
        process.result(request, {"protocolVersion": 1, "authMethods": methods})
        return True

    process = FakeProcess(initialize)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    with pytest.raises(AssertionError, match="fresh native agent"):
        await smoke.initialize_native_agent(settings)
    assert len(process.received) == 1
    assert_reaped(process)


@pytest.mark.asyncio
async def test_native_smoke_initialization_has_a_ten_second_deadline_and_reaps_child(native_smoke, monkeypatch):
    smoke, settings = native_smoke
    process = FakeProcess(lambda _process, _request: True)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    original_timeout = asyncio.timeout
    deadlines = []

    def short_deadline(seconds):
        deadlines.append(seconds)
        return original_timeout(0.02)

    monkeypatch.setattr(asyncio, "timeout", short_deadline)
    with pytest.raises(TimeoutError):
        await smoke.initialize_native_agent(settings)
    assert deadlines == [10.0]
    assert len(process.received) == 1 and process.received[0]["method"] == "initialize"
    assert_reaped(process)
