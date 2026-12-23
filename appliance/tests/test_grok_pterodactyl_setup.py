from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import shlex
import subprocess
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from test_cpu_runtime import shell, shell_path


@pytest.fixture(autouse=True)
def isolated_cli_event_loop_policy():
    # The real setup command is its own process. Its asyncio.run calls must not
    # close or replace a loop belonging to other tests in this shared process.
    previous = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(type(previous)())
    try:
        yield
    finally:
        asyncio.set_event_loop_policy(previous)


@pytest.fixture
def panel_helper(project_root, tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("grok_panel_setup", project_root / "scripts/grok_account.py")
    script = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(script)
    settings = SimpleNamespace(
        data_dir=tmp_path,
        grok_account_executable=tmp_path / "tools/grok/bin/grok",
        grok_account_home=tmp_path / "grok-account",
    )
    monkeypatch.setattr(script, "Settings", SimpleNamespace(from_env=lambda: settings))
    install = Mock(return_value=settings.grok_account_executable)
    signin = Mock(return_value=0)
    status = AsyncMock(return_value=True)
    version = Mock(return_value="grok 1.0.116 (test)")
    for name, method in (("install_agent", install), ("login", signin), ("account_status", status),
                         ("installed_version", version)):
        monkeypatch.setattr(script, name, method)
    return SimpleNamespace(script=script, settings=settings, install=install, signin=signin, status=status, version=version)


def existing_agent(helper):
    executable = helper.settings.grok_account_executable
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"fixture agent")


@pytest.mark.parametrize("installed", [False, True])
def test_panel_login_ensures_pinned_native_release_before_signin(panel_helper, capsys, installed):
    helper = panel_helper
    if installed:
        existing_agent(helper)
    events = []
    helper.install.side_effect = lambda settings: events.append("install") or settings.grok_account_executable
    helper.signin.side_effect = lambda settings: events.append("login") or 0

    async def status(settings):
        events.append("status")
        return True

    helper.status.side_effect = status
    assert helper.script.main(["panel-setup", "--mode", "login"]) == 0
    assert events == ["install", "login", "status"]
    output = capsys.readouterr()
    assert "Floodman Grok account setup mode" in output.out
    assert "Call services are stopped" in output.out
    assert "GROK_ACCOUNT_SETUP=off" in output.out
    assert "restart Avery" in output.out
    helper.signin.assert_called_once_with(helper.settings)
    helper.version.assert_not_called()


def test_failed_login_exit_does_not_attempt_status_or_resume_services(panel_helper, capsys):
    existing_agent(panel_helper)
    panel_helper.signin.return_value = 23
    assert panel_helper.script.main(["panel-setup", "--mode", "login"]) == 23
    panel_helper.install.assert_called_once_with(panel_helper.settings)
    panel_helper.status.assert_not_awaited()
    assert "sign-in confirmed" not in capsys.readouterr().out


def test_direct_login_also_ensures_the_pinned_agent_before_browser_signin(panel_helper):
    existing_agent(panel_helper)
    events = []
    panel_helper.install.side_effect = lambda settings: events.append("install") or settings.grok_account_executable
    panel_helper.signin.side_effect = lambda settings, **kwargs: events.append("login") or 0
    assert panel_helper.script.main(["login", "--browser"]) == 0
    assert events == ["install", "login"]
    panel_helper.signin.assert_called_once_with(panel_helper.settings, browser=True)
    panel_helper.status.assert_not_awaited()


@pytest.mark.parametrize("panel", [False, True])
def test_failed_native_upgrade_prevents_any_account_signin(panel_helper, capsys, panel):
    existing_agent(panel_helper)
    panel_helper.install.side_effect = ValueError("private download failure")
    argv = ["panel-setup", "--mode", "login"] if panel else ["login"]
    assert panel_helper.script.main(argv) == 1
    panel_helper.signin.assert_not_called()
    panel_helper.status.assert_not_awaited()
    assert "private download failure" not in capsys.readouterr().err


def test_login_timeout_is_reported_without_authentication_details(panel_helper, capsys):
    panel_helper.signin.side_effect = subprocess.TimeoutExpired(["grok", "private-url"], 600, stderr="secret-code")
    assert panel_helper.script.main(["panel-setup", "--mode", "login"]) == 1
    output = capsys.readouterr()
    assert "TimeoutExpired" in output.err
    assert "private-url" not in output.err and "secret-code" not in output.err
    panel_helper.status.assert_not_awaited()


def test_unconfirmed_login_keeps_setup_failure_visible(panel_helper, capsys):
    existing_agent(panel_helper)
    panel_helper.status.return_value = False
    assert panel_helper.script.main(["panel-setup", "--mode", "login"]) == 1
    output = capsys.readouterr()
    assert "Sign-in could not be confirmed" in output.err
    assert "sign-in confirmed" not in output.out


@pytest.mark.parametrize("healthy", [False, True])
def test_panel_status_reports_signin_without_installing_or_starting_login(panel_helper, capsys, healthy):
    panel_helper.status.return_value = healthy
    assert panel_helper.script.main(["panel-setup", "--mode", "status"]) == (0 if healthy else 1)
    panel_helper.install.assert_not_called()
    panel_helper.signin.assert_not_called()
    panel_helper.version.assert_not_called()
    assert ("authenticated" if healthy else "sign-in is required") in capsys.readouterr().out


@pytest.mark.parametrize("mode", ["install", "version"])
def test_panel_single_operation_has_no_authentication_side_effects(panel_helper, mode):
    assert panel_helper.script.main(["panel-setup", "--mode", mode]) == 0
    panel_helper.signin.assert_not_called()
    panel_helper.status.assert_not_awaited()
    (panel_helper.install if mode == "install" else panel_helper.version).assert_called_once()
    (panel_helper.version if mode == "install" else panel_helper.install).assert_not_called()


def test_panel_errors_never_expose_raw_account_details(panel_helper, capsys):
    panel_helper.install.side_effect = RuntimeError("private account token and caller details")
    assert panel_helper.script.main(["panel-setup", "--mode", "install"]) == 1
    output = capsys.readouterr()
    assert "RuntimeError" in output.err
    assert "private account token" not in output.out + output.err
    panel_helper.signin.assert_not_called()


def test_invalid_panel_mode_is_rejected_before_reading_runtime_settings(panel_helper, monkeypatch):
    read_settings = Mock(side_effect=AssertionError("Invalid setup must not inspect runtime settings"))
    monkeypatch.setattr(panel_helper.script, "Settings", SimpleNamespace(from_env=read_settings))
    with pytest.raises(SystemExit) as failure:
        panel_helper.script.main(["panel-setup", "--mode", "unrecognized"])
    assert failure.value.code == 2
    read_settings.assert_not_called()


def entrypoint_probe(project_root, tmp_path, profile, *, mode, runtime_mode=None, exit_code=0):
    image = tmp_path / "image"
    virtualenv = tmp_path / "venv"
    scripts = image / "scripts"
    scripts.mkdir(parents=True)
    (virtualenv / "bin").mkdir(parents=True)
    python = virtualenv / "bin/python"
    python.write_text(
        "#!/bin/bash\nset -euo pipefail\n"
        "if [[ \"$1\" == --version ]]; then echo 'Python fixture'; exit 0; fi\n"
        "case \"$1\" in\n"
        "  */envfile.py)\n"
        "    printf 'envfile %s\\n' \"$2\" >> \"$PROBE_LOG\"\n"
        "    if [[ \"$2\" == shell-exports && -n \"${RUNTIME_SETUP_MODE:-}\" && -z \"${GROK_ACCOUNT_SETUP:-}\" ]]; then\n"
        "      printf 'export GROK_ACCOUNT_SETUP=%q\\n' \"$RUNTIME_SETUP_MODE\"\n"
        "    fi\n"
        "    exit 0;;\n"
        "  */grok_account.py)\n"
        "    printf 'helper %s\\n' \"$@\" >> \"$PROBE_LOG\"\n"
        "    printf 'data=%s\\nconfig=%s\\n' \"$DATA_DIR\" \"${CONFIG_DIR:-}\" >> \"$PROBE_LOG\"\n"
        "    exit \"$PROBE_EXIT\";;\n"
        "  *) printf 'unexpected command\\n' >> \"$PROBE_LOG\"; exit 97;;\n"
        "esac\n",
        encoding="utf-8", newline="\n",
    )
    python.chmod(0o755)
    path = "scripts/entrypoint.sh" if profile == "standalone" else "unified/entrypoint.sh"
    source = (project_root / path).read_text(encoding="utf-8")
    helper_index = source.index("grok_account.py panel-setup")
    for boundary in ("scripts/gpu-preflight.sh", "scripts/download_models.py", "export FM_HOME=", "/usr/bin/supervisord"):
        if boundary in source:
            assert helper_index < source.index(boundary), "Setup must precede normal voice/business boot"
    end = source.index("\nfi", helper_index) + len("\nfi")
    # Execute the real initialization/setup boundary, stopping the fixture before
    # any normal service boot could touch host or business resources.
    source = source[:end] + "\nprintf 'normal startup boundary\\n' >> \"$PROBE_LOG\"\nexit 0\n"
    for script in ("envfile.py", "grok_account.py"):
        source = source.replace("/opt/floodman/scripts/" + script, shlex.quote(shell_path(scripts / script)))
    source = source.replace("readonly PYTHON_BIN=/opt/voice-venv/bin/python",
                            "readonly PYTHON_BIN=" + shlex.quote(shell_path(python)))
    source = source.replace("export VIRTUAL_ENV=/opt/voice-venv",
                            "export VIRTUAL_ENV=" + shlex.quote(shell_path(virtualenv)))
    source = source.replace("/opt/floodman", shell_path(image))
    source = source.replace("/opt/voice-venv", shell_path(virtualenv))
    source = source.replace("/opt/venv", shell_path(virtualenv))
    entrypoint = tmp_path / "entrypoint.sh"
    entrypoint.write_text(source, encoding="utf-8", newline="\n")
    log = tmp_path / "probe.log"
    environment = os.environ.copy()
    for name in ("GROK_ACCOUNT_SETUP", "RUNTIME_SETUP_MODE", "RUNTIME_ENV", "PYTHON_BIN", "VIRTUAL_ENV"):
        environment.pop(name, None)
    environment.update(DATA_DIR=shell_path(tmp_path / "data"), PROBE_LOG=shell_path(log),
                       PROBE_EXIT=str(exit_code), CONFIG_DIR="parent-config")
    if mode is not None:
        environment["GROK_ACCOUNT_SETUP"] = mode
    if runtime_mode is not None:
        environment["RUNTIME_SETUP_MODE"] = runtime_mode
    result = subprocess.run([shell(), shell_path(entrypoint)], env=environment, capture_output=True,
                            text=True, timeout=10)
    return result, log.read_text(encoding="utf-8").splitlines()


@pytest.mark.parametrize("profile", ["standalone", "unified"])
def test_entrypoint_setup_executes_foreground_helper_after_env_import_only(project_root, tmp_path, profile):
    result, events = entrypoint_probe(project_root, tmp_path, profile, mode="login", exit_code=23)
    assert result.returncode == 23, result.stderr
    assert events[:3] == ["envfile validate", "envfile normalize", "envfile shell-exports"]
    assert "helper panel-setup" in events and "helper --mode" in events and "helper login" in events
    assert "normal startup boundary" not in events
    assert "unexpected command" not in events
    assert "data=" + shell_path(tmp_path / "data") in events
    assert "config=" + ("/opt/voice/config" if profile == "unified" else "parent-config") in events


@pytest.mark.parametrize("profile", ["standalone", "unified"])
@pytest.mark.parametrize("mode", [None, "", "off"])
def test_default_or_off_setup_preserves_normal_startup_boundary(project_root, tmp_path, profile, mode):
    result, events = entrypoint_probe(project_root, tmp_path, profile, mode=mode)
    assert result.returncode == 0, result.stderr
    assert events[-1] == "normal startup boundary"
    assert not any(event.startswith("helper ") for event in events)


@pytest.mark.parametrize("profile", ["standalone", "unified"])
def test_imported_setup_value_is_used_and_panel_off_takes_precedence(project_root, tmp_path, profile):
    result, events = entrypoint_probe(project_root, tmp_path / "imported", profile, mode=None, runtime_mode="status")
    assert result.returncode == 0, result.stderr
    assert "helper status" in events and "normal startup boundary" not in events
    result, events = entrypoint_probe(project_root, tmp_path / "panel", profile, mode="off", runtime_mode="login")
    assert result.returncode == 0, result.stderr
    assert events[-1] == "normal startup boundary"
    assert not any(event.startswith("helper ") for event in events)


def test_egg_exposes_setup_without_replacing_normal_startup_marker(project_root):
    egg = json.loads((project_root / "pterodactyl/egg-floodman-voice-appliance.json").read_text(encoding="utf-8"))
    variables = {item["env_variable"]: item for item in egg["variables"]}
    assert variables["GROK_ACCOUNT_SETUP"]["default_value"] == "off"
    assert variables["GROK_ACCOUNT_SETUP"]["user_editable"] is True
    startup = json.loads(egg["config"]["startup"])
    assert "supervisord started with pid" in startup["done"]
    assert "Floodman Grok account setup mode" in startup["done"]
