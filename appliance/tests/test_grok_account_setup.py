from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from app.config import Settings
from app import grok_account_setup as setup


@pytest.fixture
def configured(tmp_path, monkeypatch, project_root):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("CONFIG_DIR", str(project_root / "config"))
    monkeypatch.setenv("VOICE_LLM_PROVIDER", "grok_account")
    monkeypatch.setenv("LOCAL_AI_ONLY", "false")
    monkeypatch.setenv("PRIMARY_MODEL_PROFILE", "deckard")
    monkeypatch.setenv("LOCAL_VOICE_STACK", "standard")
    for name in ("GROK_ACCOUNT_EXECUTABLE", "GROK_ACCOUNT_HOME"):
        monkeypatch.delenv(name, raising=False)
    return Settings.from_env()


@pytest.fixture
def artifact(monkeypatch):
    monkeypatch.setattr(setup, "_platform_name", lambda: "linux-x86_64")
    binary = b"official executable test fixture"
    digest = hashlib.sha256(binary).hexdigest()
    monkeypatch.setitem(setup.PINNED_SHA256, "linux-x86_64", digest)
    return binary, digest


def install_http(monkeypatch, handler):
    original = httpx.Client
    requests = []

    def receive(request):
        requests.append(request)
        return handler(request)

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return original(transport=httpx.MockTransport(receive), **kwargs)

    monkeypatch.setattr(setup.httpx, "Client", client)
    return requests


def fake_version(monkeypatch):
    def inspect(settings, *, executable=None):
        target = executable or settings.grok_account_executable
        assert target.is_file()
        return f"grok {setup.PINNED_VERSION} (test-build)"

    monkeypatch.setattr(setup, "installed_version", inspect)


@pytest.mark.parametrize("existing", [False, True])
def test_install_downloads_pinned_native_release_and_upgrades_unified_agent(configured, artifact, monkeypatch, existing):
    binary, _ = artifact
    if existing:
        configured.grok_account_executable.parent.mkdir(parents=True)
        configured.grok_account_executable.write_bytes(b"old unified agent 2.0.25")
    fake_version(monkeypatch)
    requests = install_http(monkeypatch, lambda request: httpx.Response(200, content=binary))
    installed = setup.install_agent(configured)
    assert installed == configured.grok_account_executable
    assert installed.read_bytes() == binary
    assert installed.resolve().is_relative_to(configured.data_dir.resolve())
    assert [str(request.url) for request in requests] == ["https://x.ai/cli/grok-1.0.116-linux-x86_64"]


def test_matching_native_binary_is_reverified_and_reused_without_network(configured, artifact, monkeypatch):
    binary, _ = artifact
    configured.grok_account_executable.parent.mkdir(parents=True)
    configured.grok_account_executable.write_bytes(binary)
    fake_version(monkeypatch)
    requests = install_http(monkeypatch, lambda request: pytest.fail("Verified release must not be downloaded again"))
    assert setup.install_agent(configured) == configured.grok_account_executable
    assert requests == []


def test_install_falls_back_only_to_the_official_cdn(configured, artifact, monkeypatch):
    binary, _ = artifact
    fake_version(monkeypatch)

    def response(request):
        if request.url.host == "x.ai":
            return httpx.Response(503)
        return httpx.Response(200, content=binary)

    requests = install_http(monkeypatch, response)
    assert setup.install_agent(configured).is_file()
    assert [request.url.host for request in requests] == ["x.ai", "storage.googleapis.com"]


def test_corrupt_download_cannot_replace_an_existing_agent(configured, artifact, monkeypatch):
    configured.grok_account_executable.parent.mkdir(parents=True)
    configured.grok_account_executable.write_bytes(b"existing agent")
    install_http(monkeypatch, lambda request: httpx.Response(200, content=b"tampered"))
    with pytest.raises(ValueError, match="checksum mismatch"):
        setup.install_agent(configured)
    assert configured.grok_account_executable.read_bytes() == b"existing agent"


@pytest.mark.parametrize("destination", [
    "https://example.com/download", "http://x.ai/cli/unified/file", "https://x.ai.evil.example/cli/unified/file",
    "https://storage.googleapis.com/unrelated/file", "https://x.ai/cli/grok-1.0.116-linux-x86_64?token=secret",
    "https://x.ai/cli/install.sh", "https://x.ai/cli/unified/agent-host-2.0.25-linux-x86_64",
])
def test_redirects_cannot_leave_official_https_artifact_paths(configured, destination, monkeypatch):
    requests = install_http(monkeypatch, lambda request: httpx.Response(302, headers={"Location": destination}))
    with pytest.raises(ValueError, match="official HTTPS"):
        setup.install_agent(configured)
    assert len(requests) == 1


def test_official_redirect_is_followed_after_validation(configured, artifact, monkeypatch):
    binary, _ = artifact
    fake_version(monkeypatch)

    def response(request):
        if request.url.host == "x.ai":
            return httpx.Response(302, headers={"Location": "https://storage.googleapis.com/grok-build-public-artifacts" + request.url.path})
        return httpx.Response(200, content=binary)

    requests = install_http(monkeypatch, response)
    assert setup.install_agent(configured).is_file()
    assert len(requests) == 2


def test_install_refuses_a_destination_outside_data_dir(configured, monkeypatch):
    forbidden = configured.data_dir.parent / "outside-agent"
    with pytest.raises(ValueError, match="DATA_DIR"):
        setup.install_agent(replace(configured, grok_account_executable=forbidden))
    assert not forbidden.exists()


def test_raw_binary_download_size_is_bounded(configured, artifact, monkeypatch):
    binary, _ = artifact
    monkeypatch.setattr(setup, "MAX_BINARY_BYTES", 3)
    install_http(monkeypatch, lambda request: httpx.Response(200, content=binary))
    with pytest.raises(ValueError, match="size limit"):
        setup.install_agent(configured)
    assert not configured.grok_account_executable.exists()


@pytest.mark.parametrize("system,machine", [("Darwin", "x86_64"), ("Linux", "aarch64"), ("Windows", "ARM64")])
def test_platforms_without_reviewed_native_hashes_fail_before_network(configured, monkeypatch, system, machine):
    monkeypatch.setattr(setup.platform, "system", lambda: system)
    monkeypatch.setattr(setup.platform, "machine", lambda: machine)
    install_http(monkeypatch, lambda request: pytest.fail("Unsupported platforms must not download an agent"))
    with pytest.raises(ValueError, match="No pinned native Grok agent for this platform"):
        setup.install_agent(configured)


def test_wrong_native_version_cannot_replace_existing_agent(configured, artifact, monkeypatch):
    binary, _ = artifact
    configured.grok_account_executable.parent.mkdir(parents=True)
    configured.grok_account_executable.write_bytes(b"old unified agent")
    install_http(monkeypatch, lambda request: httpx.Response(200, content=binary))
    monkeypatch.setattr(setup, "installed_version", lambda *args, **kwargs: "grok 2.0.25 (test) [unified]")
    with pytest.raises(ValueError, match="version does not match"):
        setup.install_agent(configured)
    assert configured.grok_account_executable.read_bytes() == b"old unified agent"


@pytest.mark.parametrize("existing", [False, True])
def test_windows_native_release_requires_signature_even_when_reused(configured, artifact, monkeypatch, existing):
    binary, digest = artifact
    monkeypatch.setattr(setup, "_platform_name", lambda: "windows-x86_64")
    monkeypatch.setitem(setup.PINNED_SHA256, "windows-x86_64", digest)
    checked = []
    monkeypatch.setattr(setup, "_verify_windows_signature", lambda settings, path: checked.append(path))
    fake_version(monkeypatch)
    if existing:
        configured.grok_account_executable.parent.mkdir(parents=True)
        configured.grok_account_executable.write_bytes(binary)
    requests = install_http(monkeypatch, lambda request: httpx.Response(200, content=binary))
    assert setup.install_agent(configured).read_bytes() == binary
    assert len(checked) == 1
    assert len(requests) == (0 if existing else 1)
    if requests:
        assert requests[0].url.path == "/cli/grok-1.0.116-windows-x86_64.exe"


def test_untrusted_windows_signature_cannot_replace_existing_agent(configured, artifact, monkeypatch):
    binary, digest = artifact
    monkeypatch.setattr(setup, "_platform_name", lambda: "windows-x86_64")
    monkeypatch.setitem(setup.PINNED_SHA256, "windows-x86_64", digest)
    configured.grok_account_executable.parent.mkdir(parents=True)
    configured.grok_account_executable.write_bytes(b"previous agent")
    install_http(monkeypatch, lambda request: httpx.Response(200, content=binary))

    def reject(settings, path):
        raise ValueError("Official agent signature is not valid")

    monkeypatch.setattr(setup, "_verify_windows_signature", reject)
    monkeypatch.setattr(setup, "installed_version", lambda *args, **kwargs: pytest.fail("Do not execute an untrusted binary"))
    with pytest.raises(ValueError, match="signature"):
        setup.install_agent(configured)
    assert configured.grok_account_executable.read_bytes() == b"previous agent"


@pytest.mark.parametrize("browser,method", [(False, "--device-auth"), (True, "--oauth")])
def test_login_runs_only_the_official_flow_with_isolated_environment(configured, monkeypatch, browser, method):
    monkeypatch.setenv("XAI_API_KEY", "must-not-inherit")
    monkeypatch.setenv("HTTP_PROXY", "https://must-not-inherit")
    captured = {}

    def run(argv, **kwargs):
        captured.update(argv=argv, **kwargs)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(setup.subprocess, "run", run)
    assert setup.login(configured, browser=browser) == 0
    assert captured["argv"][:4] == [str(configured.grok_account_executable), "--no-auto-update", "login", method]
    assert captured["argv"][-2] == "--leader-socket"
    assert Path(captured["argv"][-1]).is_relative_to(configured.data_dir)
    assert captured["env"]["GROK_HOME"] == str(configured.grok_account_home)
    assert "XAI_API_KEY" not in captured["env"] and "HTTP_PROXY" not in captured["env"]
    assert "shell" not in captured and "capture_output" not in captured
    assert captured["timeout"] == setup.LOGIN_TIMEOUT_SECONDS == 600


def test_version_does_not_authenticate_or_start_a_model(configured, monkeypatch):
    invocations = []

    def run(argv, **kwargs):
        invocations.append(argv)
        return SimpleNamespace(stdout="grok 1.0.116 (test-build)\n", returncode=0)

    monkeypatch.setattr(setup.subprocess, "run", run)
    assert setup.installed_version(configured).startswith("grok 1.0.116 ")
    assert invocations == [[str(configured.grok_account_executable), "--no-auto-update", "--version"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("remote", [False, True])
async def test_status_distinguishes_authenticated_account_from_local_fallback(configured, monkeypatch, remote):
    import app.grok_account as provider_module
    provider = SimpleNamespace(health=AsyncMock(return_value=True), close=AsyncMock(), remote_healthy=remote)
    monkeypatch.setattr(provider_module, "GrokAccountLLM", lambda settings: provider)
    assert await setup.account_status(configured) is remote
    provider.health.assert_awaited_once()
    provider.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_status_can_probe_signin_before_runtime_cloud_mode_is_enabled(configured, monkeypatch):
    import app.grok_account as provider_module
    original = replace(configured, local_ai_only=True, voice_llm_provider="auto")
    captured = []

    def create(settings):
        captured.append(settings)
        return SimpleNamespace(health=AsyncMock(return_value=True), remote_healthy=True)

    monkeypatch.setattr(provider_module, "GrokAccountLLM", create)
    assert await setup.account_status(original) is True
    assert captured[0].local_ai_only is False and captured[0].voice_llm_provider == "grok_account"
    assert original.local_ai_only is True and original.voice_llm_provider == "auto"


def test_setup_errors_do_not_print_provider_exception_details(configured, monkeypatch, project_root, capsys):
    spec = importlib.util.spec_from_file_location("grok_account_setup_script", project_root / "scripts/grok_account.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)

    def failing_version(settings):
        raise RuntimeError("private account token and caller data")

    monkeypatch.setattr(script, "installed_version", failing_version)
    assert script.main(["version"]) == 1
    output = capsys.readouterr()
    assert "RuntimeError" in output.err
    assert "private account token" not in output.err


@pytest.fixture
def probe_script(project_root):
    spec = importlib.util.spec_from_file_location("grok_account_probe_cli", project_root / "scripts/grok_account.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def isolated_cli_loop_policy():
    # asyncio.run clears its policy's current loop. Synchronous CLI tests must
    # not clear the loop policy used by later baseline audio tests.
    original = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(asyncio.DefaultEventLoopPolicy())
    try:
        yield
    finally:
        asyncio.set_event_loop_policy(original)


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,success", [
    ("Avery is ready.", True), ("  AVERY IS READY.\n", True),
    ("Avery is ready. More commentary.", False), (None, False),
    ("private unexpected answer with account information", False),
])
async def test_probe_uses_only_a_fixed_account_turn_and_never_local_fallback(
    configured, monkeypatch, capsys, answer, success,
):
    import app.grok_account as provider_module
    original = replace(configured, local_ai_only=True, voice_llm_provider="auto",
                       grok_account_local_fallback=True, grok_account_timeout_seconds=4)
    selected = []
    provider = SimpleNamespace(_chat=AsyncMock(return_value=answer), close=AsyncMock())

    def create(settings):
        selected.append(settings)
        return provider

    monkeypatch.setattr(provider_module, "GrokAccountLLM", create)
    result = await setup.account_probe(original)
    assert result["success"] is success
    assert set(result) == {"success", "elapsed_ms", "request_budget_seconds"}
    assert result["elapsed_ms"] >= 0 and result["request_budget_seconds"] == 15
    assert selected[0].local_ai_only is False and selected[0].voice_llm_provider == "grok_account"
    assert selected[0].grok_account_local_fallback is False
    assert selected[0].grok_account_timeout_seconds == 15
    provider._chat.assert_awaited_once_with(
        [{"role": "system", "content": "You are Avery. Reply exactly: Avery is ready."},
         {"role": "user", "content": "Account connection test."}],
        max_tokens=32, temperature=0.0,
    )
    provider.close.assert_awaited_once()
    assert original.local_ai_only is True and original.voice_llm_provider == "auto"
    assert original.grok_account_local_fallback is True and original.grok_account_timeout_seconds == 4
    output = capsys.readouterr()
    assert output.out == output.err == ""


@pytest.mark.asyncio
async def test_probe_deadline_cancels_a_stalled_account_request(configured, monkeypatch):
    import app.grok_account as provider_module
    cancelled = asyncio.Event()

    async def stalled(*_args, **_kwargs):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    provider = SimpleNamespace(_chat=stalled)
    monkeypatch.setattr(provider_module, "GrokAccountLLM", lambda settings: provider)
    monkeypatch.setattr(setup, "PROBE_BUDGET_SECONDS", 0.02)
    started = time.perf_counter()
    result = await setup.account_probe(configured)
    assert result["success"] is False
    assert cancelled.is_set()
    assert time.perf_counter() - started < 1


@pytest.mark.asyncio
async def test_probe_does_not_report_authentication_exception_details(configured, monkeypatch, capsys, caplog):
    import app.grok_account as provider_module

    async def failed_chat(*_args, **_kwargs):
        logging.getLogger("app.grok_account").warning("private provider error containing an account token")
        raise RuntimeError("private account token and caller data")

    provider = SimpleNamespace(_chat=failed_chat)
    monkeypatch.setattr(provider_module, "GrokAccountLLM", lambda settings: provider)
    result = await setup.account_probe(configured)
    assert result["success"] is False
    assert "private" not in json.dumps(result)
    output = capsys.readouterr()
    assert output.out == output.err == ""
    assert "private account token" not in caplog.text
    assert "private provider error" not in caplog.text
    logging.getLogger("app.grok_account").warning("Normal provider diagnostics still work")
    assert "Normal provider diagnostics still work" in caplog.text


@pytest.mark.parametrize("argv", [["probe"], ["panel-setup", "--mode", "probe"]])
@pytest.mark.parametrize("success", [False, True])
def test_explicit_probe_cli_reports_only_the_bounded_result(
    configured, monkeypatch, capsys, probe_script, isolated_cli_loop_policy, argv, success,
):
    request = AsyncMock(return_value={"success": success, "elapsed_ms": 123.4,
                                     "request_budget_seconds": 999, "answer": "private unexpected answer"})
    monkeypatch.setattr(probe_script, "account_probe", request)
    assert probe_script.main(argv) == (0 if success else 1)
    output = capsys.readouterr()
    result = json.loads(output.out.strip().splitlines()[-1])
    assert result == {"success": success, "elapsed_ms": 123.4, "request_budget_seconds": 15}
    assert "private unexpected answer" not in output.out + output.err
    request.assert_awaited_once()


def test_probe_configuration_failure_does_not_print_exception_details(
    configured, monkeypatch, capsys, probe_script, isolated_cli_loop_policy,
):
    def broken():
        raise RuntimeError("private account token and caller data")

    monkeypatch.setattr(probe_script.Settings, "from_env", broken)
    assert probe_script.main(["probe"]) == 1
    output = capsys.readouterr()
    result = json.loads(output.out)
    assert result["success"] is False and result["request_budget_seconds"] == 15
    assert result["elapsed_ms"] >= 0
    assert output.err == "" and "private" not in output.out and "RuntimeError" not in output.out


@pytest.mark.parametrize("mode", ["install", "login", "status", "version"])
@pytest.mark.parametrize("panel", [False, True])
def test_other_setup_operations_never_consume_a_probe_reply(
    configured, monkeypatch, probe_script, isolated_cli_loop_policy, mode, panel,
):
    request = AsyncMock(side_effect=AssertionError("A model reply needs an explicit probe invocation"))
    monkeypatch.setattr(probe_script, "account_probe", request)
    monkeypatch.setattr(probe_script, "install_agent", lambda settings: settings.grok_account_executable)
    monkeypatch.setattr(probe_script, "login", lambda settings, **kwargs: 0)
    monkeypatch.setattr(probe_script, "account_status", AsyncMock(return_value=True))
    monkeypatch.setattr(probe_script, "installed_version", lambda settings: "grok 1.0.116 (test)")
    argv = ["panel-setup", "--mode", mode] if panel else [mode]
    assert probe_script.main(argv) == 0
    request.assert_not_awaited()


def test_pterodactyl_probe_option_discloses_account_usage(project_root):
    egg = json.loads((project_root / "pterodactyl/egg-floodman-voice-appliance.json").read_text(encoding="utf-8"))
    setup_mode = next(item for item in egg["variables"] if item["env_variable"] == "GROK_ACCOUNT_SETUP")
    assert "probe" in setup_mode["rules"].partition("in:")[2].split(",")
    assert "consumes account usage" in setup_mode["description"]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer,stop,phase,safe_stop", [
    ("private unexpected answer", "end_turn", "complete", "end_turn"),
    ("private partial answer", "max_tokens", "prompt", "max_tokens"),
    ("private partial answer", "private stop reason", "prompt", "unknown"),
    ("", "end_turn", "prompt", "end_turn"),
])
async def test_probe_reports_safe_diagnostics_for_marker_mismatch_and_incomplete_output(
    configured, monkeypatch, capsys, caplog, answer, stop, phase, safe_stop,
):
    import app.grok_account as provider_module
    from test_grok_account import FakeProcess

    def handler(process, request):
        if request["method"] == "session/prompt":
            process.chunk(answer)
            process.result(request, {"stopReason": stop})
            return True

    process = FakeProcess(handler)
    monkeypatch.setattr(provider_module.asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    result = await setup.account_probe(configured)
    assert result["success"] is False
    assert result["diagnostics"] == {
        "phase": phase, "stop_reason": safe_stop, "response_length": len(answer),
    }
    assert "private" not in json.dumps(result)
    output = capsys.readouterr()
    assert output.out == output.err == ""
    assert "private" not in caplog.text
    assert process.waited and process.returncode is not None


@pytest.mark.parametrize("diagnostics,expected", [
    ({"phase": "prompt", "stop_reason": "private token", "response_length": 100000,
      "answer": "private reply", "url": "https://private.example/token"},
     {"phase": "prompt", "stop_reason": "unknown", "response_length": 4096}),
    ({"phase": "private account token", "stop_reason": "end_turn", "response_length": 12}, None),
    ({"phase": ["private account token"], "response_length": 12}, None),
    ({"phase": "prompt", "stop_reason": ["private token"], "response_length": "private reply"},
     {"phase": "prompt", "stop_reason": "unknown", "response_length": 0}),
])
def test_probe_cli_whitelists_diagnostics_even_if_the_probe_result_is_untrusted(
    configured, monkeypatch, capsys, probe_script, isolated_cli_loop_policy, diagnostics, expected,
):
    request = AsyncMock(return_value={
        "success": False, "elapsed_ms": 12.3, "diagnostics": diagnostics,
        "exception": "private account token", "answer": "private model response",
    })
    monkeypatch.setattr(probe_script, "account_probe", request)
    assert probe_script.main(["probe"]) == 1
    output = capsys.readouterr()
    result = json.loads(output.out)
    summary = {"success": False, "elapsed_ms": 12.3, "request_budget_seconds": 15}
    if expected is not None:
        summary["diagnostics"] = expected
    assert result == summary
    assert output.err == "" and "private" not in output.out
