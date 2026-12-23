# Grok answering setup

Grok can handle the appliance's model-backed answering work while Asterisk,
speech recognition, speech synthesis, intake state, and business actions stay in
the existing application. This is an xAI text-model integration, not a Grok
Realtime Voice or SIP connection. It works with both voice engines. Optional
naturalized wording is available through `VOICE_ENGINE=tel_agent`.

## Configure the answering model

Create an API key in the [xAI console](https://console.x.ai/), enable API billing,
and enter the key directly in the server's secret environment configuration.
Do not paste the key into chat, commit it to the repository, or put it in a
browser-facing setting. API usage is billed separately from Grok chat
subscriptions.

For Grok answers with the existing local speech stack, set these values in
Pterodactyl Startup or `DATA_DIR/runtime.env`:

```dotenv
VOICE_LLM_PROVIDER=xai
LOCAL_AI_ONLY=false
XAI_API_KEY=your-private-xai-api-key
XAI_MODEL=grok-4.3
XAI_REASONING_EFFORT=none
XAI_TIMEOUT_SECONDS=4
XAI_LOCAL_FALLBACK=false
VOICE_ENGINE=tel_agent
TEL_AGENT_NATURALIZE=true
DEEPGRAM_API_KEY=
ELEVENLABS_API_KEY=
ELEVENLABS_VOICE_ID=
```

Keep `PRIMARY_MODEL_PROFILE=deckard`; a custom local model profile is not
required. Blank speech-provider credentials explicitly when retaining local
Faster-Whisper and Kokoro, because `LOCAL_AI_ONLY=false` also permits configured
cloud speech providers. Existing SIP, Twilio, team-recipient, speech-model, and
business settings still apply.

| Setting | Behavior |
|---|---|
| `VOICE_LLM_PROVIDER=auto` | Default. Preserves existing provider selection and local-profile behavior. |
| `VOICE_LLM_PROVIDER=local` | Selects the local LLM for answering. |
| `VOICE_LLM_PROVIDER=xai` | Explicitly selects Grok; requires `LOCAL_AI_ONLY=false` and an xAI API key. |
| `XAI_MODEL=grok-4.3` | Default model. Selects a current model with a non-reasoning option. |
| `XAI_REASONING_EFFORT=none` | Default for low-latency answering on Grok 4.3. Confirm supported effort values before changing models. |
| `XAI_TIMEOUT_SECONDS=4` | Per-request deadline; bounded to 0.2-15 seconds. |
| `XAI_LOCAL_FALLBACK=false` | Uses deterministic recovery without starting a local LLM for answering. Set `true` to permit local model fallback. |

Optional wording still has the separate `TEL_AGENT_WORDING_BUDGET_MS` budget
(1200 ms by default). A slow optional rewrite can therefore fall back to its
approved line before the xAI request deadline. A cloud model does not guarantee
fast speech recognition, synthesis, endpointing, or carrier playback.

When xAI is selected and local fallback is disabled, the appliance skips local
LLM download and startup unless enabled primary background jobs require that
model. In particular, `POST_CALL_BRIEFINGS_ENABLED=true` with
`BRIEFING_BACKEND=primary` still needs the resident local model. Grok answering
does not move those background jobs to xAI. Local speech models are still
required and may download on first boot.

Primary local learning analysis pauses when no local LLM is running; queued
analyses remain pending and the Learning page shows the paused state. Enable
`XAI_LOCAL_FALLBACK=true` or configure a separate private briefing backend to
resume analysis. History imports can continue independently.

## Apply the source and settings

Build an appliance image containing this integration, update the existing
server to that image, and restart the container after saving the settings.
Changing environment values cannot add this integration to an older image.
Follow the repository's normal image build and deployment process; this guide
does not publish an image or modify a live server.

Keep runtime configuration under `DATA_DIR`; the normal persistent file is
`/home/container/data/runtime.env`. Pterodactyl Startup values take precedence
over that file, including retained `LOCAL_AI_ONLY=true` or provider values.
Set conflicting values at their effective source before restarting. Do not
expose the local AI, AudioSocket, ARI, AMI, or SQLite services publicly.

## Data and call behavior

The adapter sends caller text, bounded conversation history and intake context,
and selected approved knowledge to the configured xAI text model. This can
include caller-provided contact and service details. Audio remains on the
existing speech-provider path; this adapter does not upload audio to xAI.
No server-side conversation storage is requested, and the integration enables
no model tools, web search, or X search. The adapter uses outbound HTTPS to
`https://api.grok.com/v1/chat/completions`; it needs no public AI listener.

Application code remains responsible for routing, transfers, consent,
suppression, verification, quiet hours, DNC, reassignment, frequency rules,
and business-tool authorization. Grok output cannot grant itself permission
to call a business tool, verify a caller, or change a destination. Business
records are still written locally before remote synchronization.

Missing credentials, configuration errors, timeouts, provider failures, and
invalid model output do not give the cloud model authority over call handling.
During calls, approved deterministic replies remain available; optional local
completion fallback is controlled separately by `XAI_LOCAL_FALLBACK`.

Before using the configuration for live calls, check `/ready`, run the local
conversation simulator, then test the intended carrier with brief answers,
spelled contact details, interruptions, partial hangups, and existing emergency
and transfer cases. Verify recorded provider errors and response timings in the
call diagnostics. A passing simulator does not establish telephone audio quality
or latency.

`/ready` identifies `xai-grok` and the selected Grok model. If xAI is unavailable,
`llm_degraded=true` reports the outage while speech-ready call handling remains
ready to use approved responses. A healthy optional local fallback does not hide
that degraded state.

To return to the fully local answering configuration, set
`VOICE_LLM_PROVIDER=local` and `LOCAL_AI_ONLY=true`, then restart. Allow the
pinned local LLM to download or load if it was skipped in xAI mode.

## Official xAI references

- [Grok 4.3 model and reasoning options](https://docs.grok.com/developers/models/grok-4.3)
- [Reasoning effort and unsupported parameters](https://docs.grok.com/developers/model-capabilities/text/reasoning)
- [Chat Completions API](https://docs.grok.com/developers/rest-api-reference/inference/chat-completions)
- [Retired fast-model migration](https://docs.grok.com/developers/migration/may-15-retirement)

The older fast non-reasoning slugs now redirect to Grok 4.3. Grok 4.7 requires
reasoning, so `XAI_REASONING_EFFORT=none` is not valid for that model; use a
supported setting such as `low` if selecting it. xAI labels Chat Completions
as a legacy API and recommends Responses for new standalone applications;
this appliance uses the compatible text-completion interface for its bounded
answering requests.
