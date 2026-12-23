#!/usr/bin/env python3
"""Set up Avery's dedicated Grok account agent without a developer API key."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

source_root = Path(__file__).resolve().parents[1]
if (source_root / "app").is_dir():
    sys.path.insert(0, str(source_root))

from app.config import Settings
from app.grok_account import safe_agent_diagnostics
from app.grok_account_setup import PROBE_BUDGET_SECONDS, account_probe, account_status, install_agent, installed_version, login


def run_probe(settings: Settings) -> int:
    result = asyncio.run(account_probe(settings))
    summary = {
        "success": result["success"] is True,
        "elapsed_ms": result["elapsed_ms"],
        "request_budget_seconds": PROBE_BUDGET_SECONDS,
    }
    diagnostics = safe_agent_diagnostics(result.get("diagnostics"))
    if diagnostics:
        summary["diagnostics"] = diagnostics
    print(json.dumps(summary), flush=True)
    return 0 if summary["success"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("install", help="Install the pinned official Grok agent under DATA_DIR")
    signin = commands.add_parser("login", help="Sign in directly through the official Grok account flow")
    signin.add_argument("--browser", action="store_true", help="Use local browser sign-in instead of a device code")
    commands.add_parser("status", help="Check account-agent authentication without requesting a model reply")
    commands.add_parser("version", help="Print the installed agent version without signing in")
    commands.add_parser("probe", help="Request one fixed synthetic account reply; consumes account usage")
    panel = commands.add_parser("panel-setup", help="Run one maintenance setup operation from Pterodactyl Startup")
    panel.add_argument("--mode", required=True, choices=("install", "login", "status", "version", "probe"))
    args = parser.parse_args(argv)
    probe_invocation = args.command == "probe" or (args.command == "panel-setup" and args.mode == "probe")
    started = time.perf_counter()
    try:
        settings = Settings.from_env()
        if args.command == "panel-setup":
            print("Floodman Grok account setup mode", flush=True)
            print("Call services are stopped during setup. Set GROK_ACCOUNT_SETUP=off and restart afterward.", flush=True)
            if args.mode == "install":
                print(f"Official Grok agent installed: {install_agent(settings)}", flush=True)
            elif args.mode == "login":
                print("Ensuring the pinned native Grok agent under DATA_DIR.", flush=True)
                install_agent(settings)
                result = login(settings)
                if result != 0:
                    return result
                if not asyncio.run(account_status(settings)):
                    print("Sign-in could not be confirmed. Keep setup mode enabled and check account access.", file=sys.stderr)
                    return 1
                print("Grok account sign-in confirmed. Set GROK_ACCOUNT_SETUP=off and restart Avery.", flush=True)
            elif args.mode == "status":
                healthy = asyncio.run(account_status(settings))
                print("Grok account agent is authenticated." if healthy else
                      "Grok account sign-in is required.", flush=True)
                return 0 if healthy else 1
            elif args.mode == "probe":
                return run_probe(settings)
            else:
                print(installed_version(settings), flush=True)
            return 0
        if args.command == "install":
            print(f"Official Grok agent installed: {install_agent(settings)}")
        elif args.command == "login":
            install_agent(settings)
            return login(settings, browser=args.browser)
        elif args.command == "status":
            healthy = asyncio.run(account_status(settings))
            print("Grok account agent is authenticated." if healthy else
                  "Grok account agent is unavailable; run install/login and check account access.")
            return 0 if healthy else 1
        elif args.command == "version":
            print(installed_version(settings))
        elif args.command == "probe":
            return run_probe(settings)
        return 0
    except KeyboardInterrupt:
        print("Grok account setup interrupted.", file=sys.stderr)
        return 130
    except Exception as exc:
        if probe_invocation:
            print(json.dumps({"success": False, "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
                              "request_budget_seconds": PROBE_BUDGET_SECONDS}), flush=True)
            return 1
        # CLI/provider errors can contain credentials or sign-in response bodies.
        # Report their type only; passwords, tokens and caller data never print.
        print(f"Grok account setup failed ({type(exc).__name__}). Check the configured paths and official agent access.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
