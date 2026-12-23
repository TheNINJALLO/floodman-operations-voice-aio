# Avery through your Grok account

This provider runs a dedicated Avery agent using the official Grok Build agent
and your Grok account's sign-in. You do not supply an xAI developer API key.
The agent has its own sessions; it does not reuse an existing Grok.com chat,
its conversation history, or the browser's session cookies.

This is an experimental answering integration. Account access depends on your
Grok plan and current product permissions. Successful sign-in does not establish
telephone response times or carrier audio quality.

Setup pins the native Grok CLI **1.0.116** for Linux x86_64 and Windows x86_64.
It downloads the raw `grok-1.0.116-<platform>` artifact (`.exe` on Windows) from
the official `x.ai/cli` feed or its Google Cloud Storage fallback under
`grok-build-public-artifacts/cli`, checks a pinned SHA256, and also requires a
valid timestamped X Corp. signature on Windows. Other platforms are unavailable
until their artifacts have verified pins. The unified `agent-host` CLI is not
used for this account sign-in flow. Setup does not execute an installer script
or change `PATH`.

The dedicated agent home pins account-only authentication in `requirements.toml`:
`[grok_com_config] preferred_method = "oidc"` and `disable_api_key_auth = true`.
Existing requirements are preserved and must contain both settings. This also
prevents an unavailable cached session from starting another sign-in flow during
a call. The requested model is supplied to the agent command and session setup;
the appliance rejects a session that does not confirm that model.

## Configure the appliance

Build an appliance image containing this integration, then set these values in
Pterodactyl Startup or `DATA_DIR/runtime.env`:

```dotenv
VOICE_LLM_PROVIDER=grok_account
LOCAL_AI_ONLY=false
GROK_ACCOUNT_MODEL=grok-4.3
GROK_ACCOUNT_TIMEOUT_SECONDS=4
GROK_ACCOUNT_LOCAL_FALLBACK=false
GROK_ACCOUNT_SETUP=off
VOICE_ENGINE=tel_agent
DEEPGRAM_API_KEY=
ELEVENLABS_API_KEY=
ELEVENLABS_VOICE_ID=
```

Keep the existing local model profile; a custom local model is not required.
Blank the cloud speech credentials explicitly to keep Faster-Whisper and Kokoro
local when `LOCAL_AI_ONLY=false`. Your SIP, Twilio, and business settings still
apply. Pterodactyl Startup values override `runtime.env`, including a retained
`LOCAL_AI_ONLY=true`.

For an existing streaming trial deployment, preserve
`LOCAL_VOICE_STACK=streaming_trial`, `PRIMARY_MODEL_PROFILE=haiku8b`,
`LOCAL_AI_DEVICE=cpu`, and `VOICE_ENGINE=tel_agent`. This release permits that
speech stack with `LOCAL_AI_ONLY=false` only when
`VOICE_LLM_PROVIDER=grok_account` is explicitly selected. Streaming recognition
and Pocket TTS remain local, including when old cloud speech credentials are
present. Other cloud provider selections keep the trial's local-only guard.

| Setting | Behavior |
|---|---|
| `GROK_ACCOUNT_EXECUTABLE` | Optional path to the official agent executable. Defaults to `DATA_DIR/tools/grok/bin/grok` (`grok.exe` on Windows). |
| `GROK_ACCOUNT_HOME` | Agent configuration, sign-in, and session directory. Defaults to `DATA_DIR/grok-account` and must stay inside `DATA_DIR`. |
| `GROK_ACCOUNT_MODEL` | Requested model, default `grok-4.3`; verify your account can use it. |
| `GROK_ACCOUNT_TIMEOUT_SECONDS` | Model request and recovery budget, default four seconds, bounded to 0.2–15 seconds. Company questions use at most six seconds. Cancellation and cleanup can add bounded time afterward. |
| `GROK_ACCOUNT_LOCAL_FALLBACK` | `false` uses approved deterministic recovery. `true` also permits the configured local model. |

## Sign in on a Pterodactyl server

Use the server's Startup settings and Console for this flow. The Console feeds
the supervised application; it is not a shell for typing Python commands.
Grok sign-in runs inside the server container, so the connection does not depend
on this Windows PC remaining online.

This is a maintenance boot. Avery's phone services stay stopped while setup is
running; the unified image also leaves its business services stopped. Arrange
the restart outside active calls. Keep the current image digest and Startup
values so you can restore the previous deployment, and preserve `DATA_DIR`.
Do not reinstall the server or wipe its files for this change.

1. Deploy a rebuilt image containing this integration. The local source changes
   do not modify an existing image or live server. Have a panel administrator
   update the server's egg with the new Grok settings and setup startup marker,
   while preserving its existing values. The included egg accepts both normal
   supervisor startup and `Floodman Grok account setup mode`.
2. Set **Grok Account Setup Mode** (`GROK_ACCOUNT_SETUP`) to `login`, then start
   the server. Existing valid answering settings can remain in place during
   this setup boot. It enters setup before model downloads and service startup.
3. Watch Console. The helper ensures the pinned native agent is installed,
   replacing an older or mismatched executable, then shows the official sign-in
   page and device code. A matching verified executable is reused. Open that
   page in your browser and complete sign-in with the Grok account Avery should
   use. Do not send the code, passwords, session tokens, or browser cookies to chat.
4. The helper checks cached account sign-in and exits. The server stopping at
   this point is expected. Optionally set `GROK_ACCOUNT_SETUP=probe` and start
   once to request one fixed synthetic account reply. This explicit probe
   consumes account usage, disables local-model fallback, and uses a 15-second
   model request budget. It prints only success/failure, elapsed milliseconds,
   that budget, and fixed diagnostic labels with the response length. It does
   not print response text or use caller text or business tools. Installation,
   login, status, version checks, and CI smoke checks never run this probe.
5. Set `GROK_ACCOUNT_SETUP=off`, `VOICE_LLM_PROVIDER=grok_account`, and
   `LOCAL_AI_ONLY=false`. Retain the other
   settings above, including blank cloud speech credentials when using local
   speech recognition and synthesis.
6. Start the server normally. Check `/ready` for `llm_provider=grok-account`,
   inspect its degraded state, and run controlled carrier tests before changing
   inbound routing. An authentication check alone does not test model access
   or telephone response times. A successful synthetic probe confirms one
   account reply within its separate 15-second budget; it does not establish
   suitability for the normal four-second request budget or phone-call latency.

Other setup values are `install`, `status`, and `version`; each runs its helper
instead of the normal services, then exits. Always reset the value to `off`
before resuming calls. Setup never changes the saved provider selection for you.

Pterodactyl Startup values and defaults inherited from the Docker image take
precedence over `DATA_DIR/runtime.env`, including the image's
`LOCAL_AI_ONLY=true` and the egg's default `GROK_ACCOUNT_SETUP=off`. An older
custom egg may not expose these fields; have the panel administrator add them
to a server-specific egg copy before enabling account mode. Editing
`LOCAL_AI_ONLY` in `runtime.env` alone cannot override the image default.
Change the effective Startup field when it
exists. On an older egg without a nonempty panel value, `runtime.env` can supply
the setting, but the image still needs the new setup branch and the egg needs
the setup startup marker. Restart after changing the effective value.

Account configuration and sign-in persist under `DATA_DIR/grok-account` by
default; the executable persists under `DATA_DIR/tools/grok/bin`. Keep that
volume when updating the image. To roll back, select the previous image digest
and provider settings, keep `GROK_ACCOUNT_SETUP=off`, and restart without deleting
the persistent data.

## Setup from a container shell

Install and sign in using the appliance's setup helper on the machine that runs
the answering process. These commands require a real container shell or
node-administrator access; they are not Pterodactyl Console commands:

```text
python scripts/grok_account.py install
python scripts/grok_account.py login
python scripts/grok_account.py status
```

After sign-in, an explicitly requested synthetic probe consumes one account
reply and reports its own 15-second model request budget:

```text
python scripts/grok_account.py probe
```

The normal runtime request budget remains `GROK_ACCOUNT_TIMEOUT_SECONDS` (four
seconds by default). The probe does not use saved calls, notify staff, or alter
business records.

Installed paths differ between images:

| Image | Python | Helper | Application path |
|---|---|---|---|
| Standalone | `/opt/venv/bin/python` | `/opt/floodman/scripts/grok_account.py` | `/opt/floodman` |
| Unified | `/opt/voice-venv/bin/python` | `/opt/floodman/scripts/grok_account.py` | `/opt/voice` |

The unified helper uses `PYTHONPATH=/opt/voice` and
`CONFIG_DIR=/opt/voice/config`. In either image, keep `DATA_DIR` set to the
container's persistent data directory. `panel-setup --mode login` performs the
same pinned-agent verification or upgrade, device sign-in, and status sequence
as the Startup maintenance flow.

The helper uses the official agent. Complete the account sign-in yourself at
the official page shown by the command. Do not send passwords, session tokens,
or browser cookies to chat. Sign-in on your desktop does not automatically sign
in an agent inside a server container; run setup against that container's
persistent `DATA_DIR` when deploying there.

`status` checks whether the CLI advertises and accepts cached account sign-in;
it sends no model prompt. A successful status check does not verify the selected
model's entitlement or speed. When signed out, the CLI advertises interactive
sign-in instead; live calls never start that interactive flow or fall back to an
API key.

Do not assume an older appliance image bundles the agent. Changing environment
values cannot add the integration or executable to an existing image. Keep the
agent executable and its supported version available when rebuilding or moving
the server. Use `python scripts/grok_account.py version` to inspect the installed
version.

## Call behavior and state

Only bounded answering context is sent to the account-linked agent: caller text,
the selected approved knowledge, and the context needed to phrase the current
reply. The configured speech stack continues to handle audio. The agent does not
receive business tools, shell access, file-editing tools, web search, or authority
to route calls. Application code keeps control of consent, suppression,
verification, quiet hours, DNC, reassignment, frequency, transfers, and business
operations. Records are written locally before remote synchronization.

The native ACP session profile supplies the full Avery instructions, disables
project and skill discovery and MCP inheritance, and removes its sole curated
tool through an explicit deny filter. Interactive CLI tool and prompt flags
are not used as ACP controls. Verify the native agent's
`shell.turn.tool_prep_done` log reports `tool_count=0` during the synthetic probe
before enabling account answering.

Account state, configuration, logs, and sessions belong under `DATA_DIR`.
Treat the agent home as credential storage: protect the persistent volume and
include it only in access-controlled backups. No ARI, AMI, AudioSocket, local AI,
or SQLite endpoint needs public access for this connection.

The native agent runs in its own process for each request, with shared leader
mode disabled so the tool and web-search restrictions apply to every session.
Its account state and any socket path stay under `DATA_DIR`, isolated from other
Grok installations. An interrupted request sends `session/cancel`, closes the
client, and reaps its process.
Cancellation is best effort at the agent; its bounded local cleanup is separate
from the model request deadline. Grok account usage and privacy settings apply
to submitted answering context, and the CLI can retain local session history.

Missing executables and unavailable or expired account sign-in are reported as
degraded operation while approved call responses remain available. Preflight
does not read or print account tokens. Check the setup helper's status and
`/ready` before testing.

With local fallback disabled, startup skips the large local LLM download and
process unless enabled primary post-call briefings need it. Local speech models
still download and start. Primary local learning analysis pauses while no local
LLM is running; use a separate private briefing backend or enable local fallback
to resume it. These background tasks are not moved to your Grok account.

Optional wording also has `TEL_AGENT_WORDING_BUDGET_MS` (1200 ms by default), so
a slow agent may fall back to the approved reply before the four-second account
request budget expires. Test brief replies, spelled contact details, noise,
interruptions, emergency transfers, authentication expiry, and concurrent calls
over the intended carrier before changing real inbound routing.

To return to local answering, set `VOICE_LLM_PROVIDER=local` and
`LOCAL_AI_ONLY=true`, then restart and allow local weights to download or load.

## Official references

- [Grok agent setup and account sign-in](https://docs.grok.com/build/overview)
- [Browser and device authentication](https://docs.grok.com/build/enterprise#authentication)
- [Agent scripting and ACP](https://docs.grok.com/build/cli/headless-scripting)
- [Agent configuration and `GROK_HOME`](https://docs.grok.com/build/settings/reference)

Grok Bot's MCP connectors and webhook routines are separate integrations. They
can support business workflows, but do not establish a synchronous telephone
answering connection to an existing Grok.com conversation.
