# GPU Tuner for Unraid (Docker container)

Unraid Docker packaging of [willboyden/gpu-tuner](https://github.com/willboyden/gpu-tuner), maintained in [0sy/gpu-tuner-unraid](https://github.com/0sy/gpu-tuner-unraid). It adds a password-protected WebUI, persistent appdata, remembered browser sessions, password reset and a Community Applications template to upstream GPU Tuner.

A native Unraid plugin version is available in [0sy/gpu-tuner-unraid-plugin](https://github.com/0sy/gpu-tuner-unraid-plugin). Do not install or run both versions at the same time; they control the same GPUs and default to port `8765`.

**Next beta release:** `1.4.0-unraid.1-beta.1` merges upstream GPU Tuner 1.4.0 (Help panel, `(i)` pop-ups, read-only Config files builder and config validation) into the Unraid container. The currently published `latest` image points to `1.3.1-unraid.1-beta.3`; publish `1.4.0-unraid.1-beta.1` through the image workflow before updating the listing.

Read the [Unraid installation and operation guide](docs/unraid.md) for template setup, credential recovery, remembered-login behavior, networking and old-layout migration.

## Features

- NVIDIA GPU monitoring, power limits, fan curves/modes, clock caps and a combined GPU power budget
- Password-login WebUI with Remember me, session logout, password reset and login throttling
- Host/Origin validation, optional reverse-proxy `PUBLIC_URL` support and rate limiting
- Persistent configuration, GPU state and WebUI credentials in `/data` (Unraid appdata)
- Bridge-network container with the WebUI on port `8765`
- GPU Tuner 1.4.0 Help panel, `(i)` pop-up explanations and read-only Config files builder adapted to appdata paths
- Docker health-safe supervisor with fan restoration on shutdown

## Installation

The Community Applications template is `templates/gpu-tuner.xml`; the image is published to `ghcr.io/0sy/gpu-tuner-unraid:latest` (and versioned tags such as `1.4.0-unraid.1-beta.1`).

Required template fields:

- **WebUI URL** (`GPU_TUNER_PUBLIC_URL`): browser address, for example `http://YOUR-UNRAID-IP:8765` or `https://gpu-tuner.example.com`
- **Initial WebUI Password** (`GPU_TUNER_INITIAL_PASSWORD`): 12–1024 characters for first-run setup

After the first successful login, remove the initial-password variable in Advanced View and apply again so the plaintext is removed from the container configuration and saved template.

Default appdata path: `/mnt/user/appdata/gpu-tuner` (`/data` inside the container). The template uses `--gpus all --cap-add=SYS_ADMIN --stop-timeout=45` and bridge networking.

Optional GPU Tuner 1.4.0 config files in appdata:

- `config/config.json` — daemon settings (`allowed_uid`, `gpu_budget_w`, `interval_s`)
- `ui/.config/gpu-tuner/hosts.json` — remote machine definitions
- `state/state.json` — saved GPU settings

## Publishing

Run the **Publish Unraid image** GitHub Actions workflow with a version such as `1.4.0-unraid.1-beta.1`. It builds, runs the Unraid/upstream test suites and installed-image smoke tests, and pushes both the version tag and `:latest` to GHCR. Existing CA-installed containers using `:latest` detect the new registry digest; use **Force Update** if Unraid's update checker shows stale status.

## Security

- The WebUI is served over HTTP inside the container. Use a trusted LAN or place it behind an HTTPS reverse proxy/VPN before exposing it beyond your local network.
- Restrict access to the appdata directory: it contains the password hash, remembered-session digests and any optional SSH keys.
- Keep the container image updated; the image drops the WebUI to uid `10001` and keeps the root daemon behind a Unix socket with UID authorization.

## Repository layout

- `container/Dockerfile`, `container/entrypoint.py` — image and first-run/supervisor entrypoint
- `templates/gpu-tuner.xml`, `ca_profile.xml` — Community Applications metadata
- `gpu_tuner/`, `web/` — upstream GPU Tuner 1.4.0 plus Unraid authentication/UI adaptations
- `tests/test_unraid_*.py`, `tests/container_install_smoke.py`, `tests/gpu-tuner-test.sh` — regression checks
- `docs/unraid.md`, `docs/release-candidate.md` — operation and release notes

## Support

Report Unraid packaging issues at [0sy/gpu-tuner-unraid/issues](https://github.com/0sy/gpu-tuner-unraid/issues). Include the Unraid version, NVIDIA driver version, GPU model, image tag and relevant logs. Remove passwords, session tokens and credential hashes before sharing files or logs.

## Acknowledgments

GPU Tuner was created by [willboyden](https://github.com/willboyden). The Unraid container packaging is maintained by [0sy](https://github.com/0sy), with assistance from [OpenAI Codex](https://openai.com/codex/) on packaging, WebUI authentication, testing and documentation.
