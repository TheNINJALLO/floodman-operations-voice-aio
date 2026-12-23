from __future__ import annotations

import asyncio
import importlib
import json
import sys
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.config import Settings
from app.grok_account import AGENT_INSTRUCTIONS, GrokAccountLLM, account_environment
from app.llm import LocalLLM
from app.tel_agent_runtime import TelAgentLLM


CALLER = "private caller at 123 Example Street"
SECRET = "retained-key-do-not-use-or-log"
MESSAGES = [{"role": "system", "content": "Use the approved facts."}, {"role": "user", "content": CALLER}]


@pytest.fixture
def configured(monkeypatch, tmp_path, project_root):
    values = {
        "DATA_DIR": str(tmp_path),
        "CONFIG_DIR": str(project_root / "config"),
        "SERVICE_AREA_PATH": str(project_root / "config/service_area.yaml"),
        "KNOWLEDGE_DIR": str(project_root / "knowledge"),
        "VOICE_LLM_PROVIDER": "grok_account",
        "LOCAL_AI_ONLY": "false",
        "LOCAL_AI_DEVICE": "cpu",
        "LOCAL_VOICE_STACK": "standard",
        "VOICE_ENGINE": "tel_agent",
        "PRIMARY_MODEL_PROFILE": "deckard",
        "POST_CALL_BRIEFINGS_ENABLED": "false",
        "GROK_ACCOUNT_MODEL": "grok-4.3",
        "GROK_ACCOUNT_TIMEOUT_SECONDS": "4",
        "GROK_ACCOUNT_LOCAL_FALLBACK": "false",
        "DEEPGRAM_API_KEY": "",
        "ELEVENLABS_API_KEY": "",
        "ELEVENLABS_VOICE_ID": "",
        "XAI_API_KEY": SECRET,
        "GROQ_API_KEY": SECRET,
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    settings = Settings.from_env()
    settings.grok_account_executable.parent.mkdir(parents=True, exist_ok=True)
    settings.grok_account_executable.write_bytes(b"mock executable only")
    return settings


class FakeWriter:
    def __init__(self, process):
        self.process = process
        self.closed = False

    def write(self, data):
        for line in data.splitlines():
            request = json.loads(line)
            self.process.received.append(request)
            self.process.accept(request)

    async def drain(self):
        pass

    def close(self):
        self.closed = True

    async def wait_closed(self):
        pass


class FakeProcess:
    def __init__(self, handler=None):
        self.stdout = asyncio.StreamReader(limit=2 * 1024 * 1024)
        self.stderr = None
        self.stdin = FakeWriter(self)
        self.returncode = None
        self.pid = 123456
        self.received = []
        self.handler = handler
        self.tasks = []
        self.exited = asyncio.Event()
        self.prompted = asyncio.Event()
        self.waited = False
        self.terminated = False
        self.killed = False

    def send(self, message):
        self.stdout.feed_data(json.dumps(message).encode() + b"\n")

    def result(self, request, value):
        self.send({"jsonrpc": "2.0", "id": request["id"], "result": value})

    def chunk(self, text, *, session="call-session", kind="agent_message_chunk"):
        self.send({"jsonrpc": "2.0", "method": "session/update", "params": {
            "sessionId": session, "update": {"sessionUpdate": kind, "content": {"type": "text", "text": text}},
        }})

    def session_result(self, request):
        model = request["params"]["_meta"]["modelId"]
        return {"sessionId": "call-session", "models": {"currentModelId": model}}

    def accept(self, request):
        if "method" not in request:
            return
        if self.handler is not None:
            handled = self.handler(self, request)
            if hasattr(handled, "__await__"):
                self.tasks.append(asyncio.create_task(handled))
                return
            if handled:
                return
        method = request["method"]
        if method == "initialize":
            self.result(request, {"protocolVersion": 1, "authMethods": [{"id": "cached_token"}, {"id": "xai.api_key"}]})
        elif method == "authenticate":
            self.result(request, {})
        elif method == "session/new":
            self.result(request, self.session_result(request))
        elif method == "session/prompt":
            self.prompted.set()
            self.chunk("Approved ")
            self.chunk("answer.")
            self.result(request, {"stopReason": "end_turn"})

    def terminate(self):
        self.terminated = True
        self.returncode = -15
        self.exited.set()
        self.stdout.feed_eof()

    def kill(self):
        self.killed = True
        self.returncode = -9
        self.exited.set()
        self.stdout.feed_eof()

    async def wait(self):
        self.waited = True
        await self.exited.wait()
        return self.returncode


@pytest.fixture
def subprocesses(monkeypatch):
    seen = []
    processes = []

    def install(handler=None, *, spawn_error=None):
        async def create(*args, **kwargs):
            seen.append((args, kwargs))
            if spawn_error is not None:
                raise spawn_error
            process = FakeProcess(handler)
            processes.append(process)
            return process

        monkeypatch.setattr("app.grok_account.asyncio.create_subprocess_exec", create)
        return seen, processes

    yield install
    for process in processes:
        for task in process.tasks:
            task.cancel()


def requests(process, method):
    return [item for item in process.received if item.get("method") == method]


def assert_reaped(process):
    assert process.terminated or process.killed
    assert process.waited
    assert process.returncode is not None


async def collect(stream):
    return [part async for part in stream]


def test_account_provider_identity_has_no_model_api_key_requirement(configured):
    settings = replace(configured, xai_api_key="")
    provider = GrokAccountLLM(settings)
    assert isinstance(provider, TelAgentLLM)
    assert provider.provider_name == "grok-account"
    assert provider.model_name == "grok-4.3"


def test_dedicated_account_home_pins_session_auth_without_replacing_existing_settings(configured):
    policy = configured.grok_account_home / "requirements.toml"
    account_environment(configured)
    original = policy.read_text(encoding="utf-8") + '\n[cli]\nchannel = "stable"\n'
    policy.write_text(original, encoding="utf-8")
    account_environment(configured)
    assert policy.read_text(encoding="utf-8") == original
    assert 'preferred_method = "oidc"' in original
    assert 'disable_api_key_auth = true' in original


@pytest.mark.parametrize("content", [
    '[grok_com_config]\npreferred_method = "api_key"\n',
    '[grok_com_config]\npreferred_method = "oidc"\ndisable_api_key_auth = false\n',
    'private-token = "' + SECRET + '"\n',
])
def test_account_home_refuses_unpinned_auth_and_preserves_the_existing_file(configured, content):
    configured.grok_account_home.mkdir(parents=True, exist_ok=True)
    policy = configured.grok_account_home / "requirements.toml"
    policy.write_text(content, encoding="utf-8")
    with pytest.raises(ValueError) as error:
        account_environment(configured)
    assert SECRET not in str(error.value)
    assert policy.read_text(encoding="utf-8") == content


@pytest.mark.asyncio
@pytest.mark.parametrize("model,effort", [("grok-4.3", "none"), ("grok-4.3-latest", "none"), ("grok-4.7", "low"), ("other", "")])
async def test_account_effort_is_supported_and_consistent_for_agent_and_session(configured, subprocesses, model, effort):
    seen, processes = subprocesses()
    await GrokAccountLLM(replace(configured, grok_account_model=model))._chat(MESSAGES)
    args, _ = seen[0]
    assert args.index("agent") < args.index("-m") < args.index("stdio")
    session = requests(processes[0], "session/new")[0]["params"]["_meta"]
    assert session.get("reasoningEffort", "") == effort
    if effort:
        assert args.index("agent") < args.index("--reasoning-effort") < args.index("stdio")
        assert args[args.index("--reasoning-effort") + 1] == effort
    else:
        assert "--reasoning-effort" not in args


@pytest.mark.asyncio
async def test_account_chat_uses_cached_sign_in_and_complete_acp_answer(configured, subprocesses):
    seen, processes = subprocesses()
    assert await GrokAccountLLM(configured)._chat(MESSAGES, max_tokens=80, temperature=0.2) == "Approved answer."
    command, _ = seen[0]
    assert "--no-leader" in command and "--leader" not in command
    process = processes[0]
    initialized = requests(process, "initialize")[0]["params"]
    assert not initialized.get("clientCapabilities", {}).get("fs")
    assert not initialized.get("clientCapabilities", {}).get("terminal")
    authentication = requests(process, "authenticate")[0]["params"]
    assert authentication["methodId"] == "cached_token"
    assert authentication["_meta"]["headless"] is True
    session = requests(process, "session/new")[0]["params"]
    assert session["mcpServers"] == []
    assert session["_meta"]["modelId"] == "grok-4.3"
    assert session["_meta"]["reasoningEffort"] == "none"
    profile = session["_meta"]["agentProfile"]
    assert profile["promptMode"] == "full" and profile["promptBody"] == AGENT_INSTRUCTIONS
    assert profile["injectDefaultTools"] is False
    assert profile["tools"] == profile["disallowedTools"] == ["read_file"]
    assert profile["toolConfig"] == {"tools": [{"id": "GrokBuild:read_file"}]}
    assert profile["agentsMd"] is profile["discoverSkills"] is profile["inheritSkills"] is False
    assert profile["skills"] == profile["mcpServers"] == []
    assert profile["mcpInheritance"] == "none" and profile["maxTurns"] == 1
    assert str(configured.data_dir) in session["cwd"]
    prompt = requests(process, "session/prompt")[0]["params"]
    assert prompt["sessionId"] == "call-session"
    assert CALLER in json.dumps(prompt)
    assert SECRET not in json.dumps(process.received)
    assert_reaped(process)


@pytest.mark.asyncio
@pytest.mark.parametrize("models", [None, {}, {"currentModelId": "grok-4.7"}, "invalid"])
async def test_an_unconfirmed_or_different_model_never_receives_the_prompt(configured, subprocesses, models):
    def handler(process, request):
        if request["method"] == "session/new":
            process.result(request, {"sessionId": "call-session", "models": models})
            return True

    _, processes = subprocesses(handler)
    with pytest.raises(ValueError):
        await GrokAccountLLM(configured)._chat(MESSAGES)
    process = processes[0]
    assert not requests(process, "session/prompt")
    assert requests(process, "session/cancel")
    assert_reaped(process)


@pytest.mark.parametrize("kind,fields", [
    ("available_commands_update", {"availableCommands": []}),
    ("current_mode_update", {"currentModeId": "agent"}),
    ("config_option_update", {"configOptions": []}),
    ("session_info_update", {"title": "Avery"}),
    ("usage_update", {"used": 0, "size": 1000}),
])
@pytest.mark.asyncio
async def test_session_metadata_can_arrive_before_new_session_response(configured, subprocesses, kind, fields):
    def handler(process, request):
        if request["method"] == "session/new":
            process.send({"jsonrpc": "2.0", "method": "session/update", "params": {
                "sessionId": "call-session", "update": {"sessionUpdate": kind, **fields},
            }})
            process.result(request, process.session_result(request))
            return True

    _, processes = subprocesses(handler)
    assert await GrokAccountLLM(configured)._chat(MESSAGES) == "Approved answer."
    assert_reaped(processes[0])


@pytest.mark.parametrize("kind", ["agent_message_chunk", "tool_call", "tool_call_update"])
@pytest.mark.asyncio
async def test_text_or_tools_cannot_arrive_before_session_identity(configured, subprocesses, kind):
    def handler(process, request):
        if request["method"] == "session/new":
            process.chunk("Unattributed reply", kind=kind)
            process.result(request, process.session_result(request))
            return True

    _, processes = subprocesses(handler)
    with pytest.raises((ValueError, RuntimeError)):
        await GrokAccountLLM(configured)._chat(MESSAGES)
    assert not requests(processes[0], "session/prompt")
    assert_reaped(processes[0])


@pytest.mark.asyncio
async def test_relative_data_dir_produces_absolute_private_agent_paths(configured, subprocesses, monkeypatch):
    monkeypatch.chdir(configured.data_dir)
    settings = replace(configured, data_dir=Path("relative-data"), grok_account_executable=None, grok_account_home=None)
    seen, processes = subprocesses()
    assert await GrokAccountLLM(settings)._chat(MESSAGES) == "Approved answer."
    args, options = seen[0]
    data = settings.data_dir.resolve()
    assert Path(args[0]).is_absolute()
    assert Path(options["cwd"]).is_absolute()
    assert Path(options["cwd"]).is_relative_to(data)
    leader = Path(args[args.index("--leader-socket") + 1])
    assert leader.is_absolute() and leader.is_relative_to(data)
    for name in ("GROK_HOME", "XDG_CACHE_HOME", "TMPDIR", "TEMP", "TMP"):
        path = Path(options["env"][name])
        assert path.is_absolute() and path.is_relative_to(data)
    assert requests(processes[0], "session/new")[0]["params"]["cwd"] == options["cwd"]


@pytest.mark.parametrize("location", ["runtime/grok-account", "cache/grok-account"])
def test_symlinked_agent_work_or_cache_cannot_escape_data_dir(configured, location):
    data = configured.data_dir / "contained"
    outside = configured.data_dir / "outside"
    outside.mkdir()
    link = data / location
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(outside, target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("Creating directory symlinks is unavailable on this host")
    settings = replace(configured, data_dir=data, grok_account_executable=None, grok_account_home=None)
    with pytest.raises(ValueError, match="DATA_DIR"):
        account_environment(settings)
    assert list(outside.iterdir()) == []


@pytest.mark.asyncio
async def test_spawn_has_no_shell_tools_external_keys_or_external_runtime_files(configured, subprocesses, monkeypatch):
    for name in ("OPENAI_API_KEY", "ANTHROPIC_API_KEY", "CURSOR_API_KEY", "GROK_AUTH_TOKEN", "HTTPS_PROXY"):
        monkeypatch.setenv(name, SECRET)
    seen, _ = subprocesses()
    await GrokAccountLLM(configured)._chat(MESSAGES)
    args, options = seen[0]
    assert str(args[0]) == str(configured.grok_account_executable)
    command = args.index("agent")
    assert args[command : command + 4] == ("agent", "--no-leader", "-m", configured.grok_account_model)
    assert "--always-approve" not in args and "--yolo" not in args
    assert {"--no-auto-update", "--disable-web-search"}.issubset(args)
    assert options.get("shell") is not True
    assert options["stderr"] == asyncio.subprocess.DEVNULL
    assert str(configured.data_dir / "runtime/grok-account") in args[args.index("--leader-socket") + 1]
    env = options["env"]
    assert env["GROK_MEMORY"] == env["GROK_SUBAGENTS"] == "0"
    assert SECRET not in env.values()
    assert env["GROK_HOME"] == str(configured.grok_account_home)
    assert str(configured.data_dir) in str(options["cwd"])
    for name in ("TMP", "TEMP", "TMPDIR"):
        if name in env:
            assert str(configured.data_dir) in env[name]


@pytest.mark.asyncio
async def test_health_authenticates_without_spending_a_model_turn(configured, subprocesses):
    _, processes = subprocesses()
    provider = GrokAccountLLM(configured)
    assert await provider.health() is True
    assert provider.remote_healthy is True
    process = processes[0]
    assert requests(process, "authenticate")
    assert not requests(process, "session/prompt")
    assert_reaped(process)


@pytest.mark.asyncio
async def test_health_allows_native_cold_start_without_requesting_a_model_turn(configured, monkeypatch):
    provider = GrokAccountLLM(configured)
    seen = []

    async def cold_start(messages, **kwargs):
        seen.append(messages)
        await asyncio.sleep(2.1)
        return ""

    monkeypatch.setattr(provider, "_agent", cold_start)
    assert await provider.health() is True
    assert provider.remote_healthy is True
    assert seen == [None]


@pytest.mark.asyncio
async def test_health_cancels_a_stalled_agent_within_the_configured_budget(configured, monkeypatch):
    provider = GrokAccountLLM(replace(configured, grok_account_timeout_seconds=0.2))
    cancelled = asyncio.Event()

    async def stalled(messages, **kwargs):
        assert messages is None
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    monkeypatch.setattr(provider, "_agent", stalled)
    assert await provider.health() is False
    assert provider.remote_healthy is False
    assert cancelled.is_set()


@pytest.mark.asyncio
async def test_health_without_executable_is_false(configured):
    provider = GrokAccountLLM(replace(configured, grok_account_executable=configured.data_dir / "not-installed"))
    assert await provider.health() is False
    assert provider.remote_healthy is False


@pytest.mark.asyncio
async def test_fresh_account_sessions_prevent_cross_caller_history(configured, subprocesses):
    _, processes = subprocesses()
    provider = GrokAccountLLM(configured)
    await provider._chat(MESSAGES)
    await provider._chat([{"role": "user", "content": "Second unrelated caller"}])
    assert len(processes) == 2
    assert CALLER not in json.dumps(processes[1].received)
    assert all(len(requests(process, "session/new")) == 1 for process in processes)


@pytest.mark.parametrize("reason", ["cancelled", "max_tokens", "max_turn_requests", "refusal", "unknown", None])
@pytest.mark.asyncio
async def test_only_normal_complete_turns_are_accepted(configured, subprocesses, reason):
    def handler(process, request):
        if request["method"] == "session/prompt":
            process.chunk("Partial question")
            process.result(request, {"stopReason": reason})
            return True

    _, processes = subprocesses(handler)
    with pytest.raises((ValueError, RuntimeError)):
        await GrokAccountLLM(configured)._chat(MESSAGES)
    assert_reaped(processes[0])


@pytest.mark.parametrize("kind", ["empty", "thought-only", "eof", "error", "oversized"])
@pytest.mark.asyncio
async def test_invalid_model_output_cannot_become_a_spoken_reply(configured, subprocesses, kind):
    def handler(process, request):
        if request["method"] != "session/prompt":
            return False
        if kind == "thought-only":
            process.chunk("Private model thought", kind="agent_thought_chunk")
        elif kind == "eof":
            process.chunk("An unfinished")
            process.stdout.feed_eof()
            return True
        elif kind == "error":
            process.send({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -1, "message": SECRET + CALLER}})
            return True
        elif kind == "oversized":
            process.chunk("x" * 300000)
        process.result(request, {"stopReason": "end_turn"})
        return True

    _, processes = subprocesses(handler)
    with pytest.raises((ValueError, RuntimeError)):
        await GrokAccountLLM(configured)._chat(MESSAGES)
    assert_reaped(processes[0])


@pytest.mark.asyncio
async def test_account_authentication_cannot_fall_back_to_retained_api_key(configured, subprocesses):
    def handler(process, request):
        if request["method"] == "initialize":
            process.result(request, {"protocolVersion": 1, "authMethods": [{"id": "xai.api_key"}]})
            return True

    _, processes = subprocesses(handler)
    provider = GrokAccountLLM(configured)
    assert await provider.health() is False
    assert not requests(processes[0], "authenticate")
    assert not requests(processes[0], "session/prompt")
    assert_reaped(processes[0])


@pytest.mark.parametrize("method", ["session/request_permission", "fs/read_text_file", "fs/write_text_file", "terminal/create"])
@pytest.mark.asyncio
async def test_unexpected_tool_and_permission_requests_are_denied(configured, subprocesses, method):
    def handler(process, request):
        if request["method"] == "session/prompt":
            process.send({"jsonrpc": "2.0", "id": 900, "method": method, "params": {"path": "private.file"}})
            return True

    _, processes = subprocesses(handler)
    with pytest.raises((ValueError, RuntimeError, TimeoutError)):
        await GrokAccountLLM(replace(configured, grok_account_timeout_seconds=0.2))._chat(MESSAGES)
    assert not requests(processes[0], "fs/read_text_file")
    assert_reaped(processes[0])


@pytest.mark.asyncio
async def test_streaming_buffers_partial_answer_until_normal_completion(configured, subprocesses):
    finish = asyncio.Event()
    partial = asyncio.Event()

    async def handler(process, request):
        if request["method"] != "session/prompt":
            # Async handlers own every request; mirror the normal handshake.
            if request["method"] == "initialize":
                process.result(request, {"protocolVersion": 1, "authMethods": [{"id": "cached_token"}]})
            elif request["method"] == "authenticate":
                process.result(request, {})
            elif request["method"] == "session/new":
                process.result(request, process.session_result(request))
            return
        process.chunk("Complete question?")
        partial.set()
        await finish.wait()
        process.result(request, {"stopReason": "end_turn"})

    subprocesses(handler)
    task = asyncio.create_task(collect(GrokAccountLLM(configured).stream_text(MESSAGES)))
    await asyncio.wait_for(partial.wait(), 1)
    assert not task.done()
    finish.set()
    assert await task == ["Complete question?"]


@pytest.mark.asyncio
async def test_cancelled_account_request_reaps_child_without_local_retry(configured, subprocesses, monkeypatch):
    def handler(process, request):
        if request["method"] == "session/prompt":
            process.prompted.set()
            return True

    _, processes = subprocesses(handler)
    fallback = AsyncMock(return_value="Must not be spoken")
    monkeypatch.setattr(LocalLLM, "_chat", fallback)
    provider = GrokAccountLLM(replace(configured, grok_account_local_fallback=True))
    task = asyncio.create_task(provider._chat(MESSAGES))
    while not processes:
        await asyncio.sleep(0)
    await asyncio.wait_for(processes[0].prompted.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert_reaped(processes[0])
    fallback.assert_not_called()
    assert requests(processes[0], "session/cancel")[0]["params"]["sessionId"] == "call-session"


@pytest.mark.asyncio
async def test_account_timeout_bounds_partial_output_and_reaps_process(configured, subprocesses):
    def handler(process, request):
        if request["method"] == "session/prompt":
            process.chunk("An unfinished question")
            return True

    _, processes = subprocesses(handler)
    started = time.monotonic()
    with pytest.raises((TimeoutError, ValueError, RuntimeError)):
        await GrokAccountLLM(replace(configured, grok_account_timeout_seconds=0.2))._chat(MESSAGES)
    assert time.monotonic() - started < 0.8
    assert_reaped(processes[0])
    assert requests(processes[0], "session/cancel")[0]["params"]["sessionId"] == "call-session"


@pytest.mark.asyncio
async def test_cloud_and_local_account_recovery_share_one_total_budget(configured, subprocesses, monkeypatch):
    async def fail_late(process, request):
        if request["method"] == "initialize":
            process.result(request, {"protocolVersion": 1, "authMethods": [{"id": "cached_token"}]})
        elif request["method"] == "authenticate":
            process.result(request, {})
        elif request["method"] == "session/new":
            process.result(request, process.session_result(request))
        elif request["method"] == "session/prompt":
            await asyncio.sleep(0.12)
            process.send({"jsonrpc": "2.0", "id": request["id"], "error": {"code": -1, "message": "Failed"}})

    async def delayed_local(*_args, **_kwargs):
        await asyncio.sleep(0.4)
        return "Too late for the caller"

    subprocesses(fail_late)
    fallback = AsyncMock(side_effect=delayed_local)
    monkeypatch.setattr(LocalLLM, "_chat", fallback)
    provider = GrokAccountLLM(replace(configured, grok_account_timeout_seconds=0.5, grok_account_local_fallback=True))
    started = time.monotonic()
    with pytest.raises((TimeoutError, ValueError, RuntimeError)):
        await provider._chat(MESSAGES)
    assert time.monotonic() - started < 0.8
    fallback.assert_awaited_once()


@pytest.mark.asyncio
async def test_cross_session_agent_chunks_cannot_become_the_callers_reply(configured, subprocesses):
    def handler(process, request):
        if request["method"] == "session/prompt":
            process.chunk("Another callers private answer", session="unrelated-call")
            process.result(request, {"stopReason": "end_turn"})
            return True

    subprocesses(handler)
    with pytest.raises((ValueError, RuntimeError)):
        await GrokAccountLLM(configured)._chat(MESSAGES)


@pytest.mark.asyncio
async def test_local_inference_is_only_used_when_explicitly_enabled(configured, subprocesses, monkeypatch):
    subprocesses(spawn_error=OSError(SECRET + CALLER))
    fallback = AsyncMock(return_value="Approved local recovery.")
    monkeypatch.setattr(LocalLLM, "_chat", fallback)
    with pytest.raises((ValueError, RuntimeError)):
        await GrokAccountLLM(configured)._chat(MESSAGES)
    fallback.assert_not_called()
    assert await GrokAccountLLM(replace(configured, grok_account_local_fallback=True))._chat(MESSAGES) == "Approved local recovery."
    fallback.assert_awaited_once()


@pytest.mark.asyncio
async def test_process_failures_do_not_leak_account_or_caller_information(configured, subprocesses, caplog):
    subprocesses(spawn_error=OSError(SECRET + CALLER))
    provider = GrokAccountLLM(configured)
    assert await provider.answer(CALLER, "Approved company facts") == ""
    assert await provider.extract("name", CALLER, {"stage": "name"}) == {}
    assert CALLER not in caplog.text and SECRET not in caplog.text


@pytest.fixture
def main_module(configured):
    previous = sys.modules.pop("app.main", None)
    module = importlib.import_module("app.main")
    yield module
    sys.modules.pop("app.main", None)
    if previous is not None:
        sys.modules["app.main"] = previous


@pytest.mark.parametrize("engine", ["local", "tel_agent"])
def test_runtime_selects_account_agent_without_changing_speech_engine(configured, main_module, monkeypatch, engine):
    monkeypatch.setattr(main_module, "settings", replace(configured, voice_engine=engine))
    runtime = main_module.Runtime()
    assert isinstance(runtime.llm, GrokAccountLLM)
    assert runtime.llm.provider_name == "grok-account"


@pytest.mark.asyncio
async def test_account_sign_out_keeps_deterministic_calls_ready(configured, main_module, monkeypatch):
    monkeypatch.setattr(main_module, "settings", configured)
    monkeypatch.setattr(main_module, "runtime", SimpleNamespace(
        ready=True,
        llm=SimpleNamespace(health=AsyncMock(return_value=False), remote_healthy=False,
                            provider_name="grok-account", model_name="grok-4.3"),
        stt=SimpleNamespace(ready=True), tts=SimpleNamespace(ready=True),
        notifier=SimpleNamespace(email=SimpleNamespace(configuration=SimpleNamespace(configured=False))),
    ))
    response = await main_module.ready()
    result = json.loads(response.body)
    assert response.status_code == 200
    assert result["ready"] is True
    assert result["llm"] is False and result["llm_degraded"] is True
    assert result["llm_provider"] == "grok-account"


@pytest.mark.asyncio
async def test_agent_diagnostics_track_fixed_stages_and_character_count(configured, subprocesses):
    provider = GrokAccountLLM(configured)
    stages = {}

    def observe(process, request):
        stages[request["method"]] = provider.last_agent_diagnostics["phase"]

    subprocesses(observe)
    answer = await provider._chat(MESSAGES)
    assert {method: stages[method] for method in ("initialize", "authenticate", "session/new", "session/prompt")} == {
        "initialize": "initialize", "authenticate": "authenticate",
        "session/new": "session_new", "session/prompt": "prompt",
    }
    assert provider.last_agent_diagnostics == {
        "phase": "complete", "stop_reason": "end_turn", "response_length": len(answer),
    }
    assert CALLER not in json.dumps(provider.last_agent_diagnostics)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason,expected", [
    ("cancelled", "cancelled"), ("max_tokens", "max_tokens"),
    ("max_turn_requests", "max_turn_requests"), ("refusal", "refusal"),
    (SECRET, "unknown"), ({"private": SECRET}, "unknown"),
])
async def test_incomplete_diagnostics_never_expose_the_partial_reply_or_raw_reason(
    configured, subprocesses, reason, expected,
):
    private_reply = "Unfinished " + CALLER + SECRET

    def handler(process, request):
        if request["method"] == "session/prompt":
            process.chunk(private_reply)
            process.result(request, {"stopReason": reason})
            return True

    _, processes = subprocesses(handler)
    provider = GrokAccountLLM(configured)
    with pytest.raises(ValueError):
        await provider._chat(MESSAGES)
    assert provider.last_agent_diagnostics == {
        "phase": "prompt", "stop_reason": expected, "response_length": len(private_reply),
    }
    assert CALLER not in json.dumps(provider.last_agent_diagnostics)
    assert SECRET not in json.dumps(provider.last_agent_diagnostics)
    assert_reaped(processes[0])

