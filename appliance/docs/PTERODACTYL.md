# Pterodactyl CPU and optional CUDA operation

CPU mode is the default. Build `Dockerfile.cpu`, set `LOCAL_AI_DEVICE=cpu` and `LOCAL_AI_ONLY=true`; no NVIDIA runtime or GPU allocation is needed. Start with one simultaneous call and the CPU budgets in [README.md](../README.md). Available RAM gives model-loading headroom, but the CPU quota, affinity, and competing workloads still determine response time. Use the new CPU image digest; the historical `gpu-appliance` workflow builds the separate unified image.

## Grok account sign-in

For a dedicated Avery agent signed in with your Grok account, use the
[Pterodactyl Grok setup guide](GROK_ACCOUNT.md#sign-in-on-a-pterodactyl-server).
This uses no developer API key and stores account state in the server's
persistent `DATA_DIR`.

The image must first be rebuilt with the integration; these source changes do
not publish an image or update a live server. Preserve the current image digest,
Startup values, and persistent data for rollback. A panel administrator should
update the server's egg with the new settings and setup startup marker without
reinstalling the server.

Set `GROK_ACCOUNT_SETUP=login` in Startup, then start the container during a
maintenance window. Watch Console for the official device sign-in page and code,
and complete sign-in in your browser. This boot verifies or upgrades to the
pinned native Grok CLI 1.0.116, then checks sign-in before exiting. The installer
supports Linux x86_64 and Windows x86_64. Phone services stay stopped during
setup; the unified image's business services also stay stopped. Console is not
a shell, so do not type the guide's Python commands there.

After setup exits, set `GROK_ACCOUNT_SETUP=off`,
`VOICE_LLM_PROVIDER=grok_account`, and `LOCAL_AI_ONLY=false`, then restart
normally. Nonempty Startup values override `runtime.env`, including an `off`
setup value. Confirm the reported provider and degraded state on `/ready`, then
test the carrier path. Account sign-in and real-call model quality have not been
validated by the local setup tests.

## Local model profiles

For optional CUDA mode, explicitly set `LOCAL_AI_DEVICE=cuda`. The node must expose an NVIDIA runtime to Docker before Wings starts this profile. Verify on the host and inside a test container:

```bash
nvidia-smi
```

The CUDA preflight requires at least 7000 MiB visible. CPU preflight skips NVIDIA checks. Both profiles still require model files, private inference/audio services, and valid carrier configuration.

The earlier CUDA deployment used these resources:

- RTX A1000 8 GB
- 8 CPU cores minimum, 12 preferred
- 32 GB RAM minimum, 64 preferred
- 150 GB free NVMe for image, models, logs, recordings, and backups
- Stable public IP and UPS

Allocations:

- `8002/tcp` web panel
- `5060/udp` or carrier-selected SIP port
- `10000-10100/udp` RTP

Do not expose ports 8081 or 8090. They are loopback-only LLM and AudioSocket services.

The first model download can take several minutes. Pterodactyl should not route production calls until `/ready` returns 200.
