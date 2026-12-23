"""Install and sign in to the official account-authenticated Grok agent."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
import platform
import re
import subprocess
import time
from dataclasses import replace
from contextvars import ContextVar
from pathlib import Path
from urllib.parse import urljoin, urlsplit

import httpx

from app.config import Settings
from app.grok_account import account_environment, account_paths

PINNED_VERSION = "2.0.25"
OFFICIAL_FEEDS = (
    "https://x.ai/cli/unified",
    "https://storage.googleapis.com/grok-build-public-artifacts/cli/unified",
)
WINDOWS_X64_SHA256 = "a9dbc7d1083fac53dae9d4d9f3601b1622290fb2b86ef4468add647ac8bdf1d3"
MAX_ARCHIVE_BYTES = 512 * 1024 * 1024
MAX_BINARY_BYTES = 1024 * 1024 * 1024
PROBE_BUDGET_SECONDS = 15.0
_probe_context = ContextVar("grok_account_connection_probe", default=False)


class _ProbeLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        return not _probe_context.get()


def _inside_data(settings: Settings, path: Path) -> Path:
    if not path.resolve().is_relative_to(settings.data_dir.resolve()):
        raise ValueError("Agent installation must stay under DATA_DIR")
    return path


def _platform_name() -> str:
    system = platform.system().lower()
    machine = platform.machine().lower()
    architecture = {"amd64": "x86_64", "x86_64": "x86_64", "arm64": "aarch64", "aarch64": "aarch64"}.get(machine)
    if system not in {"windows", "linux", "darwin"} or architecture is None:
        raise ValueError("No supported official Grok agent for this platform")
    return f"{'macos' if system == 'darwin' else system}-{architecture}"


def _official_url(url: str) -> bool:
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password or parsed.query or parsed.fragment:
        return False
    try:
        if parsed.port not in {None, 443}:
            return False
    except ValueError:
        return False
    return ((parsed.hostname == "x.ai" and parsed.path.startswith("/cli/unified/")) or
            (parsed.hostname == "storage.googleapis.com" and
             parsed.path.startswith("/grok-build-public-artifacts/cli/unified/")))


def _fetch(client: httpx.Client, url: str, destination: Path, *, limit: int) -> None:
    """Follow only verified HTTPS redirects on the two official artifact feeds."""
    temporary = destination.with_name(destination.name + ".part")
    for _ in range(4):
        if not _official_url(url):
            raise ValueError("Agent download left the official HTTPS artifact feeds")
        with client.stream("GET", url) as response:
            if response.status_code in {301, 302, 303, 307, 308}:
                location = response.headers.get("location")
                if not location:
                    raise ValueError("Invalid agent download redirect")
                url = urljoin(url, location)
                continue
            response.raise_for_status()
            total = 0
            with temporary.open("wb") as handle:
                for chunk in response.iter_bytes(1024 * 1024):
                    total += len(chunk)
                    if total > limit:
                        raise ValueError("Agent download exceeds its size limit")
                    handle.write(chunk)
            temporary.replace(destination)
            return
    raise ValueError("Too many agent download redirects")


def _sha256(path: Path) -> str:
    result = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def _checksum_file(path: Path) -> str:
    parts = path.read_text(encoding="ascii").strip().split()
    value = parts[0] if parts else ""
    if not re.fullmatch(r"[a-fA-F0-9]{64}", value):
        raise ValueError("Invalid official agent checksum")
    return value.lower()


def _verify_windows_signature(settings: Settings, path: Path) -> None:
    # The command is constant. The filename enters through the environment,
    # never through shell interpolation, and no script/profile is installed.
    command = (
        "$s=Get-AuthenticodeSignature -LiteralPath $env:FLOODMAN_GROK_VERIFY_PATH; "
        "@{status=[string]$s.Status;timestamped=($null -ne $s.TimeStamperCertificate);"
        "subject=[string]$s.SignerCertificate.Subject}|ConvertTo-Json -Compress"
    )
    environment = account_environment(settings)
    environment["FLOODMAN_GROK_VERIFY_PATH"] = str(path.resolve())
    _, _, work = account_paths(settings)
    completed = subprocess.run(
        ["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", command],
        env=environment, cwd=work, capture_output=True, text=True, timeout=60, check=True,
    )
    try:
        report = json.loads(completed.stdout)
        subject = report.get("subject", "")
        valid = (report.get("status") == "Valid" and report.get("timestamped") is True and
                 re.search(r"(?:^|,\s*)O=X Corp\.(?:,|$)", subject) and
                 re.search(r"(?:^|,\s*)CN=X Corp\.(?:,|$)", subject))
    except (ValueError, AttributeError, TypeError):
        valid = False
    if not valid:
        raise ValueError("Official agent signature is not valid, timestamped, and signed by X Corp.")


def installed_version(settings: Settings, *, executable: Path | None = None) -> str:
    selected, _, work = account_paths(settings)
    environment = account_environment(settings)
    completed = subprocess.run(
        [str(executable or selected), "--no-auto-update", "--version"],
        env=environment, cwd=work, capture_output=True, text=True, timeout=20, check=True,
    )
    line = completed.stdout.strip().splitlines()[0] if completed.stdout.strip() else ""
    if len(line) > 240 or not re.fullmatch(r"grok [0-9]+\.[0-9]+\.[0-9]+(?:[^\r\n]*)", line):
        raise ValueError("The configured executable did not identify itself as Grok")
    return line


def install_agent(settings: Settings) -> Path:
    executable, _, _ = account_paths(settings)
    _inside_data(settings, executable)
    if executable.is_symlink():
        raise ValueError("Agent install destination must not be a symbolic link")
    executable.parent.mkdir(parents=True, exist_ok=True)
    downloads = _inside_data(settings, settings.data_dir / "tools/grok/downloads")
    downloads.mkdir(parents=True, exist_ok=True)
    target = _platform_name()
    windows = target.startswith("windows-")
    suffix = ".exe" if windows else ""
    artifact = f"agent-host-{PINNED_VERSION}-{target}{suffix}"
    pinned = WINDOWS_X64_SHA256 if target == "windows-x86_64" else None
    # Reuse the already verified Windows installation without fetching again.
    if pinned and executable.is_file() and _sha256(executable) == pinned:
        _verify_windows_signature(settings, executable)
        if not installed_version(settings).startswith(f"grok {PINNED_VERSION} "):
            raise ValueError("Installed agent version does not match the pinned release")
        return executable
    checksum = downloads / (artifact + ".sha256")
    archive = downloads / (artifact + ".gz")
    staged = downloads / (artifact + ".verified" + suffix)
    timeout = httpx.Timeout(connect=10, read=120, write=10, pool=10)
    with httpx.Client(timeout=timeout, trust_env=False, follow_redirects=False) as client:
        last_error: Exception | None = None
        for feed in OFFICIAL_FEEDS:
            try:
                _fetch(client, f"{feed}/{artifact}.sha256", checksum, limit=4096)
                expected = _checksum_file(checksum)
                if pinned and expected != pinned:
                    raise ValueError("Official agent checksum differs from the pinned release")
                _fetch(client, f"{feed}/{artifact}.gz", archive, limit=MAX_ARCHIVE_BYTES)
                last_error = None
                break
            except httpx.HTTPError as exc:
                last_error = exc
        if last_error is not None:
            raise ValueError("Official Grok agent download is unavailable") from None
    total = 0
    with gzip.open(archive, "rb") as source, staged.open("wb") as destination:
        while chunk := source.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_BINARY_BYTES:
                raise ValueError("Agent binary exceeds its size limit")
            destination.write(chunk)
    if _sha256(staged) != expected:
        raise ValueError("Official Grok agent checksum mismatch")
    if windows:
        _verify_windows_signature(settings, staged)
    else:
        staged.chmod(0o700)
    if not installed_version(settings, executable=staged).startswith(f"grok {PINNED_VERSION} "):
        raise ValueError("Official agent version does not match the pinned release")
    _inside_data(settings, executable)
    staged.replace(executable)
    return executable


def login(settings: Settings, *, browser: bool = False) -> int:
    executable, _, work = account_paths(settings)
    environment = account_environment(settings)
    # Only the official CLI conducts authentication and stores its credentials.
    # It prints the login URL/device code; this helper never reads token files.
    completed = subprocess.run(
        [str(executable), "--no-auto-update", "login", "--oauth" if browser else "--device-auth",
         "--leader-socket", str(work / "a.sock")],
        env=environment, cwd=work, check=False,
    )
    return completed.returncode


async def account_status(settings: Settings) -> bool:
    from app.grok_account import GrokAccountLLM
    # A setup-only authentication probe is useful before runtime cloud mode is
    # enabled. This temporary selection never changes saved/runtime settings.
    probe = replace(settings, local_ai_only=False, voice_llm_provider="grok_account")
    provider = GrokAccountLLM(probe)
    try:
        await provider.health()
        return bool(provider.remote_healthy)
    finally:
        close = getattr(provider, "close", None)
        if close is not None:
            result = close()
            if asyncio.iscoroutine(result):
                await result


async def account_probe(settings: Settings) -> dict[str, bool | float]:
    """Request one fixed synthetic reply only when explicitly invoked."""
    from app.grok_account import GrokAccountLLM

    started = time.perf_counter()
    provider = None
    success = False
    provider_logger = logging.getLogger("app.grok_account")
    log_filter = _ProbeLogFilter()
    probe_context = _probe_context.set(True)
    provider_logger.addFilter(log_filter)
    try:
        selected = replace(
            settings, local_ai_only=False, voice_llm_provider="grok_account",
            grok_account_local_fallback=False, grok_account_timeout_seconds=PROBE_BUDGET_SECONDS,
        )
        provider = GrokAccountLLM(selected)
        async with asyncio.timeout(PROBE_BUDGET_SECONDS):
            answer = await provider._chat(
                [
                    {"role": "system", "content": "You are Avery. Reply exactly: Avery is ready."},
                    {"role": "user", "content": "Account connection test."},
                ],
                max_tokens=32, temperature=0.0,
            )
        success = isinstance(answer, str) and answer.strip().casefold() == "avery is ready."
    except Exception:
        # Response bodies and authentication exceptions never become output.
        success = False
    finally:
        try:
            close = getattr(provider, "close", None)
            if close is not None:
                try:
                    async with asyncio.timeout(0.5):
                        result = close()
                        if asyncio.iscoroutine(result):
                            await result
                except Exception:
                    success = False
        finally:
            provider_logger.removeFilter(log_filter)
            _probe_context.reset(probe_context)
    return {
        "success": success,
        "elapsed_ms": round((time.perf_counter() - started) * 1000, 1),
        "request_budget_seconds": PROBE_BUDGET_SECONDS,
    }
