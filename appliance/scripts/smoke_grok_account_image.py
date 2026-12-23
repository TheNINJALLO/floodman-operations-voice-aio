#!/usr/bin/env python3
"""Check account-agent wiring without starting models, sign-in, or network I/O."""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import importlib
import importlib.util
import io
import os
from pathlib import Path
import sys


async def initialize_native_agent(settings) -> None:
    """Check the installed Linux ABI and exact adapter argv without signing in."""
    from app.grok_account import _ACP, _close_process, account_agent_command, account_environment, account_paths

    _, _, work = account_paths(settings)
    process = None
    try:
        async with asyncio.timeout(10.0):
            process = await asyncio.create_subprocess_exec(
                *account_agent_command(settings), cwd=str(work), env=account_environment(settings),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL, limit=65536,
            )
            initialized = await _ACP(process).request("initialize", {"protocolVersion": 1, "clientCapabilities": {}})
            methods = initialized.get("authMethods") or []
            method_ids = {item.get("id") for item in methods if isinstance(item, dict)}
            assert method_ids == {"grok.com"}, "A fresh native agent must advertise interactive account sign-in only"
    finally:
        if process is not None:
            cleanup = asyncio.create_task(_close_process(process))
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
                raise
    print("Native Grok initialization passed; no authentication, session, or model request sent.")


def main(*, initialize_agent: bool = False) -> int:
    source_root = Path(__file__).resolve().parents[1]
    sys.path.insert(0, str(source_root))
    data = Path(os.getenv("DATA_DIR", "/home/container/data")).resolve()
    os.environ.update({
        "DATA_DIR": str(data), "CONFIG_DIR": str(source_root / "config"),
        "KNOWLEDGE_DIR": str(source_root / "knowledge"),
        "SERVICE_AREA_PATH": str(source_root / "config/service_area.yaml"),
        "PRIMARY_MODEL_PROFILE": "haiku8b", "LOCAL_AI_DEVICE": "cpu", "VOICE_ENGINE": "tel_agent",
        "FASTER_WHISPER_MODEL": "small.en",
        "LOCAL_VOICE_STACK": "streaming_trial", "VOICE_LLM_PROVIDER": "grok_account", "LOCAL_AI_ONLY": "false",
        "GROK_ACCOUNT_MODEL": "grok-4.7", "GROK_ACCOUNT_LOCAL_FALLBACK": "false",
        "POST_CALL_BRIEFINGS_ENABLED": "false", "BUSINESS_SUITE_EVENTS_ENABLED": "false",
        "FLOODMAN_TEAM_SMS_ENABLED": "false", "DEEPGRAM_API_KEY": "", "ELEVENLABS_API_KEY": "",
        "ELEVENLABS_VOICE_ID": "", "XAI_API_KEY": "must-not-be-inherited", "GROQ_API_KEY": "must-not-be-inherited",
    })
    from app.grok_account import GrokAccountLLM, account_environment, account_paths
    from app.pocket_tts import PocketTTS
    from app.streaming_stt import StreamingLocalSTT

    application = importlib.import_module("app.main")
    runtime = application.runtime
    settings = application.settings
    assert isinstance(runtime.llm, GrokAccountLLM)
    assert isinstance(runtime.stt, StreamingLocalSTT)
    assert isinstance(runtime.tts, PocketTTS)
    assert settings.local_voice_stack == "streaming_trial"
    assert settings.primary_model_profile == "haiku8b"
    assert not settings.local_llm_enabled
    assert not runtime.ready  # Never start services as an image check.
    assert runtime.stt.recognizer is None and runtime.tts.model is None
    child_env = account_environment(settings)
    assert "XAI_API_KEY" not in child_env and "GROQ_API_KEY" not in child_env
    assert child_env["GROK_HOME"] == str(settings.grok_account_home.resolve())
    _, home, work = account_paths(settings)
    assert home.is_relative_to(data) and work.is_relative_to(data)
    answers = runtime.knowledge.prepared_answers
    assert len(answers.entries) >= 45 and not answers.invalid_entries
    assert answers.match("Do you guys service Northern Michigan?").id == "company-northern-michigan"
    assert answers.match("What about mold removal?").id == "mold-process"
    assert runtime.llm.knowledge_tokens >= 64

    # Exercise the installed modules. Source tests alone cannot catch an
    # older intake or phone driver accidentally inherited from the base image.
    from app.intake import address_answer
    from app.intake_flow import confirmation_parts
    from app.models import IntakeState
    from app.tel_agent_phone import call_end_action
    from app.voice_core import CallSession
    state = IntakeState(call_uuid="image-smoke", address=address_answer("1-2-3 Main Street"))
    assert state.address == "123 Main Street"
    assert confirmation_parts(state, "address") == ("That's one, two, three, Main Street", "Is that the right address?")
    state.metadata["conversation"] = {"farewell_from": "address"}
    assert call_end_action(CallSession(0, state)) == ("caller_hangup", "caller_hangup")
    from app.guided_intake import offer_reply
    assert offer_reply("Yes, please.") == "accept"
    if os.getenv("FLOODMAN_GUIDED_INTAKE") == "true":
        assert settings.guided_intake
        state.metadata["conversation"]["guided"] = True
        state.phone = state.caller_number = "+12315550123"
        assert confirmation_parts(state, "phone")[0].endswith("two three one, five five five, zero one, two three")

    helper_path = source_root / "scripts/grok_account.py"
    spec = importlib.util.spec_from_file_location("grok_account_image_helper", helper_path)
    assert spec is not None and spec.loader is not None
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        try:
            helper.main(["panel-setup", "--help"])
        except SystemExit as completed:
            assert completed.code == 0
        else:
            raise AssertionError("Setup parser did not stop at help")
    assert "--mode" in output.getvalue() and "login" in output.getvalue()
    entrypoint = (source_root / "scripts/entrypoint.sh").read_text(encoding="utf-8")
    assert entrypoint.index("GROK_ACCOUNT_SETUP") < entrypoint.index("download_models.py")
    if initialize_agent:
        asyncio.run(initialize_native_agent(settings))
    print("Grok account image contract passed; streaming speech retained; no services, sign-in, or model turn started.")
    return 0


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--initialize-agent", action="store_true", help="Also initialize a mounted native agent without signing in")
    raise SystemExit(main(initialize_agent=parser.parse_args().initialize_agent))
