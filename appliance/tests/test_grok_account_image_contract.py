from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import os
import re
import shlex
import subprocess
import sys
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml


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
        "scripts/download_models.py", "scripts/entrypoint.sh", "scripts/preflight.py", "scripts/grok_account.py",
        "scripts/start-voice-control.sh", "scripts/smoke_grok_account_image.py",
        "supervisor/supervisord.conf", "templates/learning.html",
    }
    assert all((project_root / source).is_file() for source in sources)
    assert "USER container\nWORKDIR /home/container" in dockerfile
    assert not re.search(r"^(?:ENTRYPOINT|CMD|EXPOSE|HEALTHCHECK)\s", dockerfile, re.M)
    assert not re.search(r"apt-get|pip install|cmake|huggingface|curl |wget ", dockerfile)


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
